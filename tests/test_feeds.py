"""The ingest seam: transport payloads become normalized events, and the
lane ends up in the same state whichever intake path delivered them."""
import base64
import asyncio
import json
import struct

from memehound.feeds import (HeliusFirehose, HeliusMintTape,
                             PumpPortalCreates)
from memehound.launch import (CREATE_EVENT_DISC, TRADE_EVENT_DISC, LaunchLane)
from memehound.ws import WsFeed

MINT = bytes(range(32))
CURVE = bytes(range(1, 33))
DEV = bytes(range(2, 34))
OTHER = bytes(range(3, 35))


def b58(raw):
    from solders.pubkey import Pubkey
    return str(Pubkey(raw))


def create_event(name="DOG", symbol="DOG", uri="u"):
    out = CREATE_EVENT_DISC
    for s in (name, symbol, uri):
        out += struct.pack("<I", len(s)) + s.encode()
    return out + MINT + CURVE + DEV + b"\x00" * 40


def trade_event(sol_lamports, is_buy=True, user=DEV, mint=MINT):
    return (TRADE_EVENT_DISC + mint + struct.pack("<Q", sol_lamports)
            + struct.pack("<Q", 10**9) + bytes([1 if is_buy else 0])
            + user + b"\x00" * 24)


def logline(raw):
    return "Program data: " + base64.b64encode(raw).decode()


def firehose(sink):
    return HeliusFirehose("https://x", "PROG", sink, lambda *_: None)


class T:
    executor = None
    positions = {}


def lane(cfg):
    return LaunchLane(cfg, rpc=None, trader=T(), log=lambda *_: None)


def test_ws_feed_orders_copy_wallets_before_sensors():
    ws = WsFeed("https://x", lambda *_: None, lambda *_: None, max_subs=2)
    ws.want("sensorB", priority=50)
    ws.want("copyZ", priority=0)
    ws.want("copyA", priority=0)
    assert ws._ordered(ws.wanted) == ["copyA", "copyZ", "sensorB"]


def test_ws_feed_preempts_sensor_when_copy_wallet_arrives_at_cap():
    import asyncio

    sent = []

    class FakeWs:
        async def send(self, msg):
            sent.append(json.loads(msg))

    async def run():
        ws = WsFeed("https://x", lambda *_: None, lambda *_: None, max_subs=1)
        ws.want("sensor", priority=50)
        ws.sub_wallet[9] = "sensor"
        ws.subscribed.add("sensor")
        ws.want("copy", priority=0)
        stop = asyncio.Event()
        task = asyncio.create_task(ws._topup(FakeWs(), stop))
        while len(sent) < 2:
            await asyncio.sleep(0)
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return ws

    ws = asyncio.new_event_loop().run_until_complete(run())
    assert [m["method"] for m in sent[:2]] == ["logsUnsubscribe", "logsSubscribe"]
    assert sent[1]["params"][0]["mentions"] == ["copy"]
    assert "sensor" not in ws.subscribed
    assert ws.req_wallet[2] == "copy"


def test_ws_notification_keeps_subscription_generation_across_retrack(cfg):
    from memehound.tracker import Tracker

    class EmptyWs:
        async def send(self, _message):
            return None

    class Messages:
        def __init__(self, rows):
            self._rows = iter(rows)

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return json.dumps(next(self._rows))
            except StopIteration:
                raise StopAsyncIteration

    async def scenario():
        tracker = Tracker(cfg, rpc=None)
        feed = WsFeed("https://x", tracker.enqueue_sig, lambda *_: None)
        tracker.ws = feed
        tracker.track("W")
        old_generation = tracker._wallet_generation["W"]
        await feed._subscribe(EmptyWs(), "W")
        await feed._recv(Messages([{"id": 1, "result": 9}]), asyncio.Event())
        tracker.untrack("W")
        tracker.track("W")
        assert tracker._wallet_generation["W"] != old_generation
        await feed._recv(Messages([{
            "method": "logsNotification",
            "params": {"subscription": 9, "result": {"value": {
                "signature": "STALE", "err": None,
            }}},
        }]), asyncio.Event())
        return tracker

    tracker = asyncio.run(scenario())
    assert tracker.sigq.empty()


def test_ws_feed_reports_one_gap_per_disconnect_and_generation_per_connect():
    """Category 1D: losing an established stream opens exactly ONE gap —
    repeated failed reconnect attempts do not multiply it — and every
    successful (re)connect increments the connection generation and reports
    the gap reconnected."""
    events = []
    ws = WsFeed("https://x", lambda *_: None, lambda *_: None)
    ws.gap_feed = "wallet-ws"
    ws.gap_shard = "primary"
    ws.on_gap_open = lambda *a: events.append(("open", a))
    ws.on_gap_reconnected = lambda *a: events.append(("reconnected", a))

    ws._note_connected()                       # first connect: no gap
    assert ws.generation == 1
    assert events == []
    ws._note_disconnected(intentional=False)   # the stream died
    ws._note_disconnected(intentional=False)   # failed retry: same outage
    assert [kind for kind, _ in events] == ["open"]
    kind, (feed, shard, generation, boundary) = events[0]
    assert (feed, shard, generation) == ("wallet-ws", "primary", 1)
    assert boundary["disconnected_at"] > 0
    ws._note_connected()                       # back up
    assert ws.generation == 2
    assert [kind for kind, _ in events] == ["open", "reconnected"]
    _, (_, _, generation, _) = events[1]
    assert generation == 2
    ws._note_disconnected(intentional=False)   # a second outage: a new gap
    assert [kind for kind, _ in events] == ["open", "reconnected", "open"]


def test_ws_feed_intentional_shutdown_creates_no_recovery_obligation():
    events = []
    ws = WsFeed("https://x", lambda *_: None, lambda *_: None)
    ws.gap_feed = "wallet-ws"
    ws.on_gap_open = lambda *a: events.append(a)
    ws._note_connected()
    ws._note_disconnected(intentional=True)    # operator stop, not an outage
    assert events == []


def test_ws_feed_never_connected_start_is_not_a_gap():
    events = []
    ws = WsFeed("https://x", lambda *_: None, lambda *_: None)
    ws.gap_feed = "wallet-ws"
    ws.on_gap_open = lambda *a: events.append(a)
    ws._note_disconnected(intentional=False)   # handshake never succeeded
    assert events == []


def test_ws_feed_gap_listener_error_never_kills_the_feed():
    ws = WsFeed("https://x", lambda *_: None, lambda *_: None)
    ws.gap_feed = "wallet-ws"

    def boom(*_a):
        raise RuntimeError("listener bug")

    ws.on_gap_open = boom
    ws.on_gap_reconnected = boom
    ws._note_connected()
    ws._note_disconnected(intentional=False)   # must not raise
    ws._note_connected()


def test_pumpportal_reports_gaps_with_generations():
    events = []
    pp = PumpPortalCreates(lambda *_: None, lambda *_: None)
    pp.on_gap_open = lambda *a: events.append(("open", a))
    pp.on_gap_reconnected = lambda *a: events.append(("reconnected", a))
    pp._note_connected()
    assert pp.generation == 1 and events == []
    pp._note_disconnected(intentional=False)
    pp._note_disconnected(intentional=False)
    pp._note_connected()
    pp._note_disconnected(intentional=True)
    kinds = [kind for kind, _ in events]
    assert kinds == ["open", "reconnected"]
    _, (feed, shard, generation, _boundary) = events[0]
    assert (feed, shard, generation) == ("pumpportal", "primary", 1)


def test_create_logs_normalize_to_create_event():
    seen = []
    fh = firehose(seen.append)
    fh._on_logs("p", "sig", ["Program log: Instruction: Create",
                             logline(create_event()),
                             logline(trade_event(2_500_000_000))])
    assert [e["kind"] for e in seen] == ["create"]
    ev = seen[0]
    assert ev["mint"] == b58(MINT) and ev["creator"] == b58(DEV)
    assert abs(ev["dev_buy_sol"] - 2.5) < 1e-9
    assert fh.stats()["events"] == {"create": 1}
    assert fh.stats()["last_event_age_s"] is not None


def test_undecodable_create_falls_back_to_sig():
    seen = []
    firehose(seen.append)._on_logs(
        "p", "sig9", ["Program log: Instruction: Create", "Program data: !!!"])
    assert seen == [{"kind": "create_sig", "sig": "sig9"}]


def test_trade_logs_normalize_to_trade_events():
    seen = []
    fh = firehose(seen.append)
    fh._on_logs("p", "s", [logline(trade_event(1_000_000_000, user=OTHER)),
                           "Program log: noise",
                           logline(trade_event(2_000_000_000, is_buy=False))])
    assert [e["kind"] for e in seen] == ["trade", "trade"]
    assert seen[0]["user"] == b58(OTHER) and seen[0]["is_buy"]
    assert not seen[1]["is_buy"]


def test_event_path_matches_raw_log_path(cfg):
    """The parity gate: same payloads through on_program_log (old path) and
    through the firehose seam (new path) leave identical lane state."""
    payloads = [
        ("sigA", ["Program log: Instruction: Create",
                  logline(create_event()),
                  logline(trade_event(2_500_000_000))]),
        ("sigB", [logline(trade_event(1_000_000_000, user=OTHER))]),
        ("sigC", [logline(trade_event(500_000_000, user=DEV, is_buy=False))]),
        ("sigD", ["Program log: Instruction: Create", "Program data: !!!"]),
        ("sigE", ["Program log: Instruction: Buy"]),
    ]
    old, new = lane(cfg), lane(cfg)
    for sig, logs in payloads:
        old.on_program_log("p", sig, logs)
    fh = firehose(new.on_event)
    for sig, logs in payloads:
        fh._on_logs("p", sig, logs)

    assert old.seen_creates == new.seen_creates == 2
    assert old.createq.qsize() == new.createq.qsize() == 1
    assert set(old.launches) == set(new.launches)
    lo, ln_ = old.launches[b58(MINT)], new.launches[b58(MINT)]
    assert lo.creator == ln_.creator == b58(DEV)
    assert lo.dev_sold and ln_.dev_sold            # sigC: dev sold
    assert lo.trades_seen == ln_.trades_seen == 2
    assert lo.buyers.keys() == ln_.buyers.keys()
    assert lo.buyers[b58(OTHER)]["sol"] == ln_.buyers[b58(OTHER)]["sol"] == 1.0


PP_CREATE = {"signature": "s", "mint": "So1Mint", "txType": "create",
             "traderPublicKey": "DevWallet", "bondingCurveKey": "CurveAddr",
             "initialBuy": 35_000_000.0, "solAmount": 1.05,
             "vSolInBondingCurve": 31.05, "name": "Dog", "symbol": "DOG",
             "pool": "pump"}


def test_pumpportal_create_normalizes(cfg):
    seen = []
    pp = PumpPortalCreates(seen.append, lambda *_: None)
    ev = pp._normalize(dict(PP_CREATE))
    assert ev == {"kind": "create", "mint": "So1Mint", "creator": "DevWallet",
                  "curve": "CurveAddr", "symbol": "DOG", "dev_buy_sol": 1.05,
                  "mayhem": False}
    ln_ = lane(cfg)
    ln_.on_event(ev)
    assert "So1Mint" in ln_.launches
    assert ln_.launches["So1Mint"].dev_buy_sol == 1.05
    assert ln_.launches["So1Mint"].mayhem is False


def test_pumpportal_mayhem_and_thin_creates(cfg):
    """Mayhem flag rides through to the Launch; a create with no
    bondingCurveKey gets its curve derived from the mint PDA."""
    real_mint = b58(MINT)
    thin = {**PP_CREATE, "mint": real_mint, "is_mayhem_mode": True}
    del thin["bondingCurveKey"]
    pp = PumpPortalCreates(lambda *_: None, lambda *_: None)
    ev = pp._normalize(thin)
    assert ev is not None and pp.odd_shapes == 0
    assert ev["mayhem"] is True
    from memehound.launch import curve_address
    assert ev["curve"] == curve_address(real_mint)
    ln_ = lane(cfg)
    ln_.on_event(ev)
    assert ln_.launches[real_mint].mayhem is True


def test_pumpportal_ignores_acks_trades_and_other_pools():
    pp = PumpPortalCreates(lambda *_: None, lambda *_: None)
    assert pp._normalize({"message": "Successfully subscribed."}) is None
    assert pp._normalize({"txType": "buy", "mint": "M"}) is None
    assert pp._normalize({**PP_CREATE, "pool": "bonk"}) is None
    assert pp.odd_shapes == 0


def test_tape_sync_priority_cap_and_budget_shed():
    said = []
    tape = HeliusMintTape("https://x", lambda *_: None, said.append,
                          max_subs=3, mb_per_day=100)
    wanted = ["pos1", "qualA", "qualB", "youngC"]
    tape.sync(wanted, critical={"pos1"})
    assert tape.ws.wanted == {"pos1", "qualA", "qualB"}   # capped at 3
    tape.ws.bytes_in += 150_000_000                       # blow the budget
    tape.sync(wanted, critical={"pos1"})
    assert tape.ws.wanted == {"pos1"}                     # critical only
    assert tape.shedding and any("budget spent" in s for s in said)
    tape.ws.bytes_in = tape._day_start_bytes              # day-reset stand-in
    tape.sync(wanted, critical={"pos1"})
    assert not tape.shedding and len(tape.ws.wanted) == 3


def test_tape_trade_logs_reach_lane(cfg):
    ln_ = lane(cfg)
    ln_.on_event({"kind": "create", "mint": b58(MINT), "creator": b58(DEV),
                  "curve": b58(CURVE), "symbol": "DOG", "dev_buy_sol": 1.0})
    tape = HeliusMintTape("https://x", ln_.on_event, lambda *_: None)
    tape._on_logs(b58(MINT), "sig",
                  [logline(trade_event(2_000_000_000, user=OTHER))])
    l = ln_.launches[b58(MINT)]
    assert l.trades_seen == 1 and l.buyers[b58(OTHER)]["sol"] == 2.0


def test_smart_money_detection_and_accumulation(cfg):
    proven = b58(OTHER)
    said = []
    ln_ = LaunchLane(cfg, rpc=None, trader=T(), log=said.append,
                     tiers=lambda w: "proven" if w == proven else None)
    ln_.on_event({"kind": "create", "mint": "M1", "creator": "DEV",
                  "curve": "C", "symbol": "DOG", "dev_buy_sol": 1.0})
    ln_.on_event({"kind": "trade", "mint": "M1", "user": "nobody",
                  "sol": 5.0, "tok": 1.0, "is_buy": True})
    assert not ln_.launches["M1"].smart_buyers
    ln_.on_event({"kind": "trade", "mint": "M1", "user": proven,
                  "sol": 1.5, "tok": 1.0, "is_buy": True})
    ln_.on_event({"kind": "trade", "mint": "M1", "user": proven,
                  "sol": 0.5, "tok": 1.0, "is_buy": True})
    l = ln_.launches["M1"]
    assert l.smart_buyers == {proven: "proven"}
    assert abs(l.smart_sol - 2.0) < 1e-9
    assert sum("🧲" in s for s in said) == 1              # logged once
    # sells never count toward smart flow
    ln_.on_event({"kind": "trade", "mint": "M1", "user": proven,
                  "sol": 9.0, "tok": 1.0, "is_buy": False})
    assert abs(l.smart_sol - 2.0) < 1e-9


def test_pumpportal_flags_odd_create_shape_once():
    said = []
    pp = PumpPortalCreates(lambda *_: None, said.append)
    broken = {k: v for k, v in PP_CREATE.items() if k != "bondingCurveKey"}
    assert pp._normalize(dict(broken)) is None
    assert pp._normalize(dict(broken)) is None
    assert pp.odd_shapes == 2 and len(said) == 1


def test_insider_smart_buyer_loses_magnet(cfg, monkeypatch):
    """A 'smart' wallet funded by the launch's own lineage is an insider:
    🧲 revoked before any probe can fire on its buy."""
    import asyncio
    said = []
    ln_ = LaunchLane(cfg, rpc=None, trader=T(), log=said.append,
                     tiers=lambda w: "proven")
    ln_.on_event({"kind": "create", "mint": "M1", "creator": "DEV",
                  "curve": "C", "symbol": "DOG", "dev_buy_sol": 1.0})
    ln_.launches["M1"].funder = "TREASURY"
    ln_.on_event({"kind": "trade", "mint": "M1", "user": "SHILL",
                  "sol": 2.0, "tok": 1.0, "is_buy": True})
    assert ln_.launches["M1"].smart_buyers == {"SHILL": "proven"}

    async def fake_funding(rpc, wallet, sigs=None):
        return "TREASURY"                      # same funder as the launch
    monkeypatch.setattr("memehound.launch.funding_source", fake_funding)
    asyncio.new_event_loop().run_until_complete(ln_._vet_smart())
    assert ln_.launches["M1"].smart_buyers == {"SHILL": "insider"}
    assert any("insider" in s for s in said)
    # insider buys stop counting toward smart flow
    before = ln_.launches["M1"].smart_sol
    ln_.on_event({"kind": "trade", "mint": "M1", "user": "SHILL",
                  "sol": 9.0, "tok": 1.0, "is_buy": True})
    assert ln_.launches["M1"].smart_sol == before


def test_create_tape_immediate_respects_lane_parking(cfg):
    ln_ = lane(cfg)
    tape = HeliusMintTape("https://x", ln_.on_event, lambda *_: None)
    ln_.tape = tape
    ln_.on_event({"kind": "create", "mint": "MFAST", "creator": "DEV",
                  "curve": "C", "symbol": "DOG", "dev_buy_sol": 1.0})
    assert "MFAST" not in tape.ws.wanted       # parked lane saves tape spend
    cfg.launch.as_dict()["tape_when_parked"] = True
    ln_.on_event({"kind": "create", "mint": "MWATCH", "creator": "DEV",
                  "curve": "C", "symbol": "DOG", "dev_buy_sol": 1.0})
    assert "MWATCH" in tape.ws.wanted          # explicit override keeps tape hot
    tape.shedding = True
    ln_.on_event({"kind": "create", "mint": "MSHED", "creator": "DEV",
                  "curve": "C", "symbol": "DOG", "dev_buy_sol": 1.0})
    assert "MSHED" not in tape.ws.wanted       # budget shed is respected


def test_tape_day_spend_survives_restart(tmp_path, monkeypatch):
    """2026-07-07 burn incident: 8 restarts each granted a fresh daily
    budget. The carry file must make spent_today_mb() restart-proof."""
    import types
    from memehound.feeds import HeliusMintTape
    p = str(tmp_path / "tape-spent.json")

    def make():
        t = HeliusMintTape.__new__(HeliusMintTape)
        t.spent_path = p
        t._day = None
        t._day_start_bytes = 0
        t._carry_mb = 0.0
        t._persisted = 0.0
        t.ws = types.SimpleNamespace(bytes_in=0)
        return t

    t1 = make()
    t1.ws.bytes_in = 500_000_000                  # 500 MB streamed
    assert t1.spent_today_mb() >= 0               # sets day baseline... 
    t1.ws.bytes_in = 900_000_000                  # +400 MB this boot
    t1._persist_spend(1e12)                       # force write
    assert round(t1.spent_today_mb()) == 400
    t2 = make()                                   # "restart": counter resets
    t2.ws.bytes_in = 100_000_000                  # fresh socket counter
    base = t2.spent_today_mb()                    # loads carry
    assert round(base) == 400                     # yesterday's boots counted
    t2.ws.bytes_in = 200_000_000
    assert round(t2.spent_today_mb()) == 500


def test_tape_budget_shed_has_hysteresis():
    # riding the pro-rata accrual line must not toggle shed/re-arm every
    # sync pass — once shedding, re-arm only under REARM_FRAC of allowance
    tape = HeliusMintTape("https://x", lambda *_: None, lambda *_: None,
                          max_subs=3, mb_per_day=2400, ration="hourly")
    wanted = ["pos1", "qualA", "qualB"]
    tape.sync(wanted, critical={"pos1"})                  # baseline the day
    allowed = tape.allowed_mb()
    tape.ws.bytes_in += int(allowed * 1e6) + 1_000_000    # just over the line
    tape.sync(wanted, critical={"pos1"})
    assert tape.shedding
    tape.ws.bytes_in -= 2_000_000                         # just under the line
    tape.sync(wanted, critical={"pos1"})
    assert tape.shedding                                  # inside the band
    tape.ws.bytes_in = (tape._day_start_bytes
                        + int(allowed * tape.REARM_FRAC * 1e6) - 2_000_000)
    tape.sync(wanted, critical={"pos1"})
    assert not tape.shedding                              # under the band
