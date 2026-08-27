"""PumpPortal ear extensions: migrations, the account-trade mirror and its
daily event budget — all exercised at the _handle/_roster_msgs seam, no
socket (the ears doctrine: normalization is transport-free)."""
import json

from memehound.feeds import PumpPortalCreates

W1 = "W1" + "1" * 40
W2 = "W2" + "2" * 40


def make(tmp_path=None, cap=5, roster=None, api_key="k", **kw):
    events, sigs, said = [], [], []
    roster_set = {W1, W2} if roster is None else roster
    feed = PumpPortalCreates(
        events.append, said.append, api_key=api_key,
        migrations=True, account_trades=True,
        roster=lambda: roster_set,
        enqueue_sig=lambda w, s: sigs.append((w, s)),
        trade_events_per_day=cap,
        spent_path=str(tmp_path / "pp-events.json") if tmp_path else None,
        **kw)
    return feed, events, sigs, said


def trade(wallet=W1, sig="SIG1", pool="pump", side="buy"):
    return {"txType": side, "traderPublicKey": wallet, "signature": sig,
            "mint": "M1", "solAmount": 0.5, "pool": pool}


def test_migration_message_becomes_normalized_event():
    feed, events, _, _ = make()
    feed._handle({"txType": "migrate", "mint": "MINT_A", "pool": "pump-amm",
                  "signature": "S"})
    assert events == [{"kind": "migration", "mint": "MINT_A",
                       "pool": "pump-amm", "sig": "S"}]
    assert feed.events["migration"] == 1


def test_migrations_off_by_default_flag():
    events, said = [], []
    feed = PumpPortalCreates(events.append, said.append, api_key="k")
    feed._handle({"txType": "migrate", "mint": "MINT_A"})
    assert events == []             # flag off: message ignored


def test_create_still_flows_through_the_dispatcher():
    feed, events, _, _ = make()
    feed._handle({"txType": "create", "mint": "M", "traderPublicKey": "DEV",
                  "bondingCurveKey": "CURVE", "symbol": "DOG",
                  "solAmount": 1.5})
    assert events and events[0]["kind"] == "create"
    assert events[0]["dev_buy_sol"] == 1.5


def test_account_trade_mirrors_roster_wallet_to_enqueue_sig():
    feed, _, sigs, _ = make()
    feed._handle(trade(W1, "SIGX"))
    assert sigs == [(W1, "SIGX")]
    assert feed.mirror_enqueued == 1


def test_account_trade_notification_keeps_subscribed_roster_generation(cfg):
    from memehound.tracker import Tracker

    tracker = Tracker(cfg, rpc=None)
    tracker.track(W1)
    feed = PumpPortalCreates(
        lambda _event: None, lambda _line: None, api_key="k",
        account_trades=True, roster=lambda: set(tracker.wallets),
        roster_generation=lambda wallet: tracker._wallet_generation.get(wallet),
        enqueue_sig=tracker.enqueue_sig,
    )
    assert feed._roster_msgs()
    old_generation = tracker._wallet_generation[W1]

    tracker.untrack(W1)
    tracker.track(W1)
    assert tracker._wallet_generation[W1] != old_generation
    feed._handle(trade(W1, "STALE"))
    assert tracker.sigq.empty()

    # Ownership changes force a socket boundary. An old frame that was
    # already in flight cannot be relabeled with the new generation.
    assert feed._roster_msgs() == []
    assert feed._reconnect_requested
    feed._handle(trade(W1, "OLD-IN-FLIGHT"))
    assert tracker.sigq.empty()


def test_account_trade_outside_roster_is_not_enqueued():
    feed, _, sigs, _ = make()
    feed._handle(trade("SOMEONE" + "x" * 36, "SIGY"))
    assert sigs == []


def test_metered_pumpswap_events_are_counted_separately():
    feed, _, _, _ = make()
    feed._handle(trade(W1, "S1", pool="pump"))       # bonding curve: free
    feed._handle(trade(W1, "S2", pool="pump-amm"))   # PumpSwap: metered
    assert feed.day_events == 2
    assert feed.day_metered == 1


def test_daily_event_cap_stops_the_mirror_visibly(tmp_path):
    feed, _, sigs, said = make(tmp_path, cap=3)
    for i in range(5):
        feed._handle(trade(W1, f"S{i}"))
    assert feed.trade_capped
    assert len(sigs) == 2            # the capping event itself is not fed
    assert any("budget" in s and "🌧" in s for s in said)
    # capped: the roster reconciler unsubscribes everything
    feed._trade_subs = {W1, W2}
    msgs = feed._roster_msgs()
    assert msgs == [{"method": "unsubscribeAccountTrade",
                     "keys": sorted([W1, W2])}]


def test_event_spend_carry_file_survives_restart(tmp_path):
    feed, _, _, _ = make(tmp_path, cap=100)
    for i in range(7):
        feed._handle(trade(W1, f"S{i}", pool="pump-amm"))
    feed._persisted = 0.0            # force flush past the 30s throttle
    feed._persist_spent(1e12)
    fresh, _, _, _ = make(tmp_path, cap=100)
    fresh._roll_day(__import__("time").time())
    assert fresh.day_events == 7
    assert fresh.day_metered == 7


def test_roster_msgs_subscribe_then_reconcile():
    feed, _, _, _ = make()
    msgs = feed._roster_msgs()
    assert msgs == [{"method": "subscribeAccountTrade",
                     "keys": sorted([W1, W2])}]
    assert feed._roster_msgs() == []          # already reconciled
    # wallet demoted from the tracker roster -> unsubscribed
    feed._roster = lambda: {W1}
    msgs = feed._roster_msgs()
    assert msgs == [{"method": "unsubscribeAccountTrade", "keys": [W2]}]
    assert feed._trade_subs == {W1}


def test_refusal_backs_off_and_keeps_free_subs(tmp_path):
    """Wallet 3cUE… holds <0.02 SOL: PumpPortal may refuse the metered sub.
    The mirror goes dark for an hour and says so; creates keep flowing."""
    feed, events, _, said = make(tmp_path)
    feed._roster_msgs()                        # subs in place
    feed._handle({"message": "Insufficient balance to subscribe"})
    assert feed.trade_refused_until > 0
    assert feed._trade_subs == set()
    assert any("refused" in s for s in said)
    assert feed._roster_msgs() == []           # backoff: no resubscribe
    feed._handle({"txType": "create", "mint": "M", "traderPublicKey": "D",
                  "bondingCurveKey": "C", "symbol": "X", "solAmount": 1})
    assert events[-1]["kind"] == "create"      # free stream unaffected


def test_account_trades_need_a_key():
    said = []
    feed = PumpPortalCreates([].append, said.append, api_key="",
                             account_trades=True)
    assert not feed.account_trades
    assert any("pumpportal_key" in s for s in said)


def test_day_roll_rearms_the_capped_mirror(tmp_path):
    import time
    feed, _, _, said = make(tmp_path, cap=1)
    feed._handle(trade(W1, "S0"))
    assert feed.trade_capped
    feed._roll_day(time.time() + 86400)        # tomorrow: budget re-arms
    assert not feed.trade_capped
    assert any("re-armed" in s for s in said)


def test_stats_expose_the_mirror_budget():
    feed, _, _, _ = make()
    feed._handle(trade(W1, "S1", pool="pump-amm"))
    m = feed.stats()["mirror"]
    assert m["day_events"] == 1 and m["day_metered"] == 1
    assert m["cap"] == 5 and m["capped"] is False


def test_roster_msgs_are_json_serializable():
    feed, _, _, _ = make()
    for m in feed._roster_msgs():
        json.dumps(m)
