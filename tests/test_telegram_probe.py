import json
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from memehound.telegram_probe import (
    build_telegram_event,
    choose_dialog_by_name,
    enrich_chain_timing,
    latest_messages_chronological,
    parse_bonkbot_message,
    write_probe_event,
)


SOL_MINT = "So11111111111111111111111111111111111111112"


def test_parse_bonkbot_message_extracts_mint_and_market_fields():
    text = f"""
    New Pool
    $TRIPLEH
    CA: {SOL_MINT}
    MC: $1.2M
    Liquidity: $83.5K
    Price: $0.0000042
    Fresh Wallets: 12
    """

    parsed = parse_bonkbot_message(text)

    assert parsed["primary_mint"] == SOL_MINT
    assert parsed["mints"] == [SOL_MINT]
    assert parsed["symbol"] == "TRIPLEH"
    assert parsed["market_cap_usd"] == 1_200_000
    assert parsed["liquidity_usd"] == 83_500
    assert parsed["price_usd"] == 0.0000042
    assert parsed["alert_types"] == ["new_pool", "fresh_wallet"]


def test_parse_bonkbot_message_handles_trending_volume_variants():
    text = f"""
    30M Trending
    Token: Panda
    Mint: {SOL_MINT}
    Market Cap $786.6M
    LIQ $62.4K
    5m Volume: $9.8K
    """

    parsed = parse_bonkbot_message(text)

    assert parsed["symbol"] == "Panda"
    assert parsed["market_cap_usd"] == 786_600_000
    assert parsed["liquidity_usd"] == 62_400
    assert parsed["volume_5m_usd"] == 9_800
    assert parsed["alert_types"] == ["trending"]


def test_parse_bonkbot_message_recognizes_bonkbot_alert_lanes():
    assert parse_bonkbot_message("⚡ NEW TOKEN ⚡")["alert_types"] == ["new_token"]
    assert parse_bonkbot_message("🎉 TOKEN GRADUATED 🎉")["alert_types"] == [
        "graduated"
    ]
    assert parse_bonkbot_message("About To Graduate [Launchpad]")[
        "alert_types"
    ] == ["about_to_graduate"]


def test_parse_gmgn_signal_message_extracts_market_and_safety_fields():
    text = """
    👑 Pump King of the hill (KOTH)

    $revenge(revenge)
    ENUhUsjS5oYRM6cF1Ukj4HkjSAcmQ6Y9iYy4zNRtpump

    📈 5m | 1h | 6h: 265.2% | 265.2% | 265.2%
    🎲 5m TXs/Vol: 14/$7.2K
    💡 MCP: $15.3K
    💧 Liq: 51.35 SOL ($9.5K 🔥100%)
    👥 Holder: 5
    🕒 Open: 6s ago

    ✅ NoMint / ✅Blacklist / ✅Burnt
    ❌TOP 10: 48.44%
    ⏳ DEV: HOLD
    """

    parsed = parse_bonkbot_message(text)

    assert parsed["primary_mint"] == "ENUhUsjS5oYRM6cF1Ukj4HkjSAcmQ6Y9iYy4zNRtpump"
    assert parsed["symbol"] == "revenge"
    assert parsed["signal_label"] == "Pump King of the hill (KOTH)"
    assert parsed["market_cap_usd"] == 15_300
    assert parsed["liquidity_usd"] == 9_500
    assert parsed["txs_5m"] == 14
    assert parsed["volume_5m_usd"] == 7_200
    assert parsed["chg_5m_pct"] == 265.2
    assert parsed["holders"] == 5
    assert parsed["open_age_s"] == 6
    assert parsed["top10_holder_pct"] == 48.44
    assert parsed["dev_status"] == "HOLD"
    assert parsed["safety_flags"] == {
        "nomint": True,
        "blacklist": True,
        "burnt": True,
    }
    assert "pump_koth" in parsed["alert_types"]


def test_parse_gmgn_fdv_surge_message_extracts_mcp_and_liquidity():
    text = f"""
    Solana 市值飙升 FDV Surge Alert

    FDV in 5 min 🟢+$90K(+>99999%)
    $UTILIT(Utilit Coin) {SOL_MINT}

    📈 5m | 1h | 6h: >99999% | >99999% | >99999%
    🎲 5m TXs/Vol: 633/$40K
    💡 MCP: $92.1K
    💧 Liq: 164.52 SOL ($27K 🔥100%)
    👥 Holder: 345
    🕒 Open: 3min ago
    ⏳ DEV: 🚨 Sell All
    """

    parsed = parse_bonkbot_message(text)

    assert parsed["market_cap_usd"] == 92_100
    assert parsed["liquidity_usd"] == 27_000
    assert parsed["volume_5m_usd"] == 40_000
    assert parsed["txs_5m"] == 633
    assert parsed["holders"] == 345
    assert parsed["open_age_s"] == 180
    assert parsed["dev_status"] == "Sell All"
    assert "fdv_surge" in parsed["alert_types"]


def test_write_probe_event_appends_jsonl_with_parsed_payload(tmp_path):
    out = tmp_path / "bonkbot_probe.jsonl"

    write_probe_event(
        out,
        {
            "source": "telegram-bonkbot",
            "message_id": 7,
            "chat": "BonkBot Token Alerts",
            "text": f"New Pool $AAA CA: {SOL_MINT} MC: $50K",
        },
    )

    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["source"] == "telegram-bonkbot"
    assert rows[0]["parsed"]["primary_mint"] == SOL_MINT
    assert rows[0]["parsed"]["market_cap_usd"] == 50_000


def test_choose_dialog_by_name_matches_exact_case_insensitive_title():
    dialog = SimpleNamespace(name="BONKbot Token Alerts", entity=object())
    picked = choose_dialog_by_name([SimpleNamespace(name="Other"), dialog],
                                   "bonkbot token alerts")

    assert picked is dialog


def test_choose_dialog_by_name_rejects_ambiguous_title():
    dialogs = [
        SimpleNamespace(name="BONKbot Token Alerts"),
        SimpleNamespace(name="bonkbot token alerts"),
    ]

    assert choose_dialog_by_name(dialogs, "BONKbot Token Alerts") is None


def test_build_telegram_event_records_topic_and_timing_fields():
    message_time = datetime(2026, 7, 4, 12, 0, 0, tzinfo=timezone.utc)
    message = SimpleNamespace(
        id=99,
        chat_id=-100,
        sender_id=55,
        date=message_time,
        message=f"⚡ NEW TOKEN ⚡\n$AAA\nCA: {SOL_MINT}",
        reply_to=SimpleNamespace(
            forum_topic=True,
            reply_to_msg_id=1333236,
            reply_to_top_id=None,
        ),
    )

    event = build_telegram_event(
        message,
        "BONKbot Token Alerts",
        topic_titles={1333236: "New Token [Launchpad]"},
        ingest_mode="live",
        observed_ts=message_time.timestamp() + 2.5,
    )

    assert event["topic_id"] == 1333236
    assert event["topic_title"] == "New Token [Launchpad]"
    assert event["ingest_mode"] == "live"
    assert event["message_date"] == "2026-07-04T12:00:00+00:00"
    assert event["observed_at"] == "2026-07-04T12:00:02.500000+00:00"
    assert event["telegram_lag_s"] == 2.5


def test_latest_messages_chronological_preserves_latest_batch_order():
    newest_first = [
        SimpleNamespace(id=12),
        SimpleNamespace(id=11),
        SimpleNamespace(id=10),
    ]

    assert [m.id for m in latest_messages_chronological(newest_first)] == [
        10,
        11,
        12,
    ]


def test_enrich_chain_timing_records_earliest_sampled_block_time():
    class FakeRpc:
        async def signatures(self, mint, limit=25, before=None):
            assert mint == SOL_MINT
            assert limit == 25
            return [
                {"signature": "newer", "blockTime": 1005},
                {"signature": "older", "blockTime": 1000},
            ]

    row = {
        "ts": 1025.0,
        "message_date": "1970-01-01T00:16:50+00:00",
        "parsed": {"primary_mint": SOL_MINT},
    }

    asyncio.run(enrich_chain_timing(row, FakeRpc()))

    assert row["chain_first_seen_signature"] == "older"
    assert row["chain_first_seen_at"] == "1970-01-01T00:16:40+00:00"
    assert row["chain_lookup_complete"] is True
    assert row["chain_lookup_note"] == "earliest-mint-signature"
    assert row["bonkbot_after_chain_s"] == 10.0
    assert row["memehound_after_bonkbot_s"] == 15.0
    assert row["memehound_after_chain_s"] == 25.0
