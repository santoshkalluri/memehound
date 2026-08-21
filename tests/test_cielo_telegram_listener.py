import asyncio
import json
from datetime import datetime, timezone


SOL_WALLET = "HZyJNKiMYYgpvd7xK36tGkdG1xf9SkNQjNy8koSDcGyA"
OTHER_WALLET = "8CNhE46n2EidvYipH85dGYYyXEnJ7AGRY6mSXaWiW9jZ"


class _Message:
    def __init__(self, message_id, text="", *, out=False):
        self.id = message_id
        self.raw_text = text
        self.out = out
        self.date = datetime(2026, 7, 7, 18, 54, 58, tzinfo=timezone.utc)


class _ListClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = 0

    async def iter_messages(self, _entity, *, limit):
        if limit == 1:
            yield _Message(100 + self.sent)
            return
        yield _Message(102 + self.sent, self.replies[self.sent - 1])

    async def send_message(self, _entity, text):
        assert text == "/list"
        self.sent += 1
        return _Message(101 + self.sent, text, out=True)


def _swap(label, *, wallet=""):
    address = f" {wallet}" if wallet else ""
    return _Message(
        6805,
        f"#{label}{address} Swapped 1.98 #SOL ($160.99) for 13.17M #BELLA "
        "On #PumpFun @ MC: $12.2k | Age: 2h #solana | Trade | ViewTx",
    )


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


def test_refresh_rereads_roster_and_atomically_replaces_old_labels(tmp_path):
    mod = _listener_module()
    roster = tmp_path / "cielo-wallets.txt"
    health_path = tmp_path / "health.json"
    roster.write_text(SOL_WALLET + "\n", encoding="utf-8")
    client = _ListClient([
        f"old - {SOL_WALLET} mh - HZyJNK...cGyA",
        f"new - {OTHER_WALLET} mh - 8CNhE4...WiW9jZ",
    ])
    refresher = mod.LabelMapRefresher(
        [roster], wait_seconds=0, limit=12,
        health=mod.ListenerHealth(health_path), logger=lambda _line: None,
    )

    assert asyncio.run(refresher.refresh(client, object()))
    assert refresher.labels["mh"] == SOL_WALLET
    assert mod.build_cielo_alert_row(
        _swap("mh"), label_to_wallet=refresher.labels,
    )["wallet"] == SOL_WALLET

    roster.write_text(OTHER_WALLET + "\n", encoding="utf-8")
    assert asyncio.run(refresher.refresh(client, object()))

    assert refresher.labels["mh"] == OTHER_WALLET
    assert "old" not in refresher.labels
    assert refresher.labels["new"] == OTHER_WALLET
    assert mod.build_cielo_alert_row(
        _swap("mh"), label_to_wallet=refresher.labels,
    )["wallet"] == OTHER_WALLET


def test_missing_empty_or_corrupt_roster_retains_last_known_good_map(tmp_path):
    mod = _listener_module()
    roster = tmp_path / "warden-cielo.json"
    health_path = tmp_path / "health.json"
    roster.write_text(json.dumps({"wallets": [SOL_WALLET]}), encoding="utf-8")
    logs = []
    client = _ListClient([f"mh - {SOL_WALLET}"])
    health = mod.ListenerHealth(health_path)
    refresher = mod.LabelMapRefresher(
        [roster], wait_seconds=0, limit=12, health=health, logger=logs.append,
    )
    assert asyncio.run(refresher.refresh(client, object()))
    prior = dict(refresher.labels)

    roster.unlink()
    assert not asyncio.run(refresher.refresh(client, object()))
    assert refresher.labels == prior

    roster.write_text("{}", encoding="utf-8")
    assert not asyncio.run(refresher.refresh(client, object()))
    assert refresher.labels == prior

    roster.write_text("{broken", encoding="utf-8")
    assert not asyncio.run(refresher.refresh(client, object()))
    assert refresher.labels == prior

    roster.write_bytes(b"\xff")
    assert not asyncio.run(refresher.refresh(client, object()))

    assert refresher.labels == prior
    assert client.sent == 1
    persisted = json.loads(health_path.read_text(encoding="utf-8"))
    assert persisted["label_refresh_failures"] == 4
    assert persisted["label_map_status"] == "retained_after_failure"
    assert "roster" in logs[-1]


def test_empty_list_response_retains_last_known_good_map(tmp_path):
    mod = _listener_module()
    roster = tmp_path / "cielo-wallets.txt"
    roster.write_text(SOL_WALLET + "\n", encoding="utf-8")
    client = _ListClient([f"mh - {SOL_WALLET}", "no tracked wallets here"])
    refresher = mod.LabelMapRefresher(
        [roster], wait_seconds=0, limit=12,
        health=mod.ListenerHealth(tmp_path / "health.json"),
        logger=lambda _line: None,
    )
    assert asyncio.run(refresher.refresh(client, object()))
    prior = dict(refresher.labels)

    assert not asyncio.run(refresher.refresh(client, object()))
    assert refresher.labels == prior


def test_unmapped_label_alert_is_counted_but_not_written_or_seen(tmp_path):
    mod = _listener_module()
    out = tmp_path / "alerts.jsonl"
    seen = mod.SeenMessageStore(tmp_path / "seen.json")
    health_path = tmp_path / "health.json"
    health = mod.ListenerHealth(health_path)
    logs = []

    for _ in range(5):
        result = mod.process_cielo_message(
            _swap("new-wallet"),
            label_to_wallet={"old-wallet": SOL_WALLET},
            seen=seen,
            jsonl=out,
            heartbeat=tmp_path / "heartbeat.json",
            health=health,
            logger=logs.append,
        )
        assert result == "unmapped_label"

    assert not out.exists()
    assert seen.should_accept(6805)
    persisted = json.loads(health_path.read_text(encoding="utf-8"))
    assert persisted["unmapped_label_alerts"] == 5
    assert persisted["last_unmapped_label"] == "new-wallet"
    assert len(logs) < 5


def test_full_address_alert_still_writes_without_a_label_mapping(tmp_path):
    mod = _listener_module()
    out = tmp_path / "alerts.jsonl"
    seen = mod.SeenMessageStore(tmp_path / "seen.json")

    result = mod.process_cielo_message(
        _swap("mh", wallet=SOL_WALLET),
        label_to_wallet={},
        seen=seen,
        jsonl=out,
        heartbeat=tmp_path / "heartbeat.json",
        health=mod.ListenerHealth(tmp_path / "health.json"),
        logger=lambda _line: None,
    )

    assert result == "written"
    row = json.loads(out.read_text(encoding="utf-8"))
    assert row["wallet"] == SOL_WALLET
    assert not seen.should_accept(6805)
