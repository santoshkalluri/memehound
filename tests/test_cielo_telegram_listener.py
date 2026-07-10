from datetime import datetime, timezone


SOL_WALLET = "HZyJNKiMYYgpvd7xK36tGkdG1xf9SkNQjNy8koSDcGyA"
OTHER_WALLET = "8CNhE46n2EidvYipH85dGYYyXEnJ7AGRY6mSXaWiW9jZ"


def _listener_module():
    try:
        from memehound import cielo_telegram_listener
    except ModuleNotFoundError as exc:
        raise AssertionError("missing dedicated Cielo Telegram listener") from exc
    return cielo_telegram_listener


def test_cielo_list_labels_resolve_truncated_wallets():
    mod = _listener_module()
    text = (
        f"mh06 - {OTHER_WALLET} /edit_312532531 "
        "mh - HZyJNK...cGyA /edit_312665256"
    )

    labels = mod.parse_cielo_list_label_map(text, [SOL_WALLET, OTHER_WALLET])

    assert labels["mh"] == SOL_WALLET
    assert labels["#mh"] == SOL_WALLET
    assert labels["mh06"] == OTHER_WALLET
    assert labels["#mh06"] == OTHER_WALLET


def test_build_cielo_alert_row_matches_bridge_jsonl_shape():
    mod = _listener_module()

    class Message:
        id = 6805
        date = datetime(2026, 7, 7, 18, 54, 58, tzinfo=timezone.utc)
        raw_text = (
            "#mh Swapped 1.98 #SOL ($160.99) for 13.17M #BELLA "
            "On #PumpFun @ MC: $12.2k | Age: 2h #solana | Trade | ViewTx"
        )
        out = False

    row = mod.build_cielo_alert_row(
        Message(),
        label_to_wallet={"mh": SOL_WALLET},
        observed_at="2026-07-07T18:54:59+00:00",
    )

    assert row["source"] == "cielo"
    assert row["kind"] == "wallet_trade"
    assert row["wallet"] == SOL_WALLET
    assert row["side"] == "BUY"
    assert row["symbol"] == "BELLA"
    assert row["channel"] == "EVMTrackerBot"
    assert row["channel_title"] == "Cielo Free Bot #1"
    assert row["feed_key"] == "cielo:EVMTrackerBot"
    assert row["feed_kind"] == "telegram_bot"
    assert row["feed_title"] == "Cielo Wallet Alerts"
    assert row["message_id"] == 6805
    assert row["message_at"] == "2026-07-07T18:54:58+00:00"
    assert row["observed_at"] == "2026-07-07T18:54:59+00:00"
    assert row["source_key"] == "cielo:6805"
    assert row["coalesce_key"] == "cielo:6805"


def test_seen_store_persists_last_message_id(tmp_path):
    mod = _listener_module()
    state_path = tmp_path / "state.json"

    state = mod.SeenMessageStore(state_path)
    assert state.should_accept(6805)
    state.mark_seen(6805)
    assert not state.should_accept(6805)

    reloaded = mod.SeenMessageStore(state_path)
    assert not reloaded.should_accept(6805)
    assert reloaded.should_accept(6806)
