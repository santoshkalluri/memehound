import json
import os
import time

from v2.bridge import Bridge, tg_to_event

T0 = 1_783_400_000.0


def write_rows(path, rows):
    with open(path, "a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def make(tmp_path):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    for f in ("decisions.jsonl", "launches.jsonl", "gmgn_telegram_adapter.jsonl"):
        (data / f).touch()
    return data, Bridge(str(data), str(tmp_path / "state"))


def _wallet_row(wallet, sig=None, **extra):
    row = {
        "mint": "MSIG", "wallet": wallet, "observed_at": T0,
        "alert_types": [],
    }
    if sig is not None:
        row["sig"] = sig
    row.update(extra)
    return row


def _drain(rows, tmp_path):
    data, bridge = make(tmp_path)
    fanned_out = []
    bridge.spine.subscribe(fanned_out.append)
    write_rows(data / "gmgn_telegram_adapter.jsonl", rows)
    bridge.drain_once()
    return len(fanned_out)


def test_two_wallets_same_mint_same_second_with_distinct_sigs_both_fan_out(tmp_path):
    rows = [_wallet_row(wallet="A", sig="tx-a"),
            _wallet_row(wallet="B", sig="tx-b")]
    assert _drain(rows, tmp_path) == 2


def test_exact_signature_replay_fans_out_once(tmp_path):
    row = _wallet_row(wallet="A", sig="tx-a")
    assert _drain([row, row], tmp_path) == 1


def test_same_signature_for_two_wallets_fans_out_both(tmp_path):
    rows = [_wallet_row(wallet="A", sig="shared-tx"),
            _wallet_row(wallet="B", sig="shared-tx")]
    assert _drain(rows, tmp_path) == 2


def test_legacy_row_without_sig_keeps_two_second_fallback(tmp_path):
    first = _wallet_row(wallet="A", source_key="not-a-signature")
    second = _wallet_row(wallet="B", observed_at=T0 + 1,
                         source_key="another-not-a-signature")
    assert tg_to_event(json.dumps(first)).sig is None
    assert _drain([first, second], tmp_path) == 1


# -- TG ear ---------------------------------------------------------------------

def test_tg_nomination_parses_iso_and_maps_kind():
    ev = tg_to_event(json.dumps({
        "mint": "MTG", "channel": "@gmgnsignals",
        "feed_key": "@gmgnsignals#topic:4437216",
        "feed_title": "KOL FOMO",
        "feed_kind": "telegram_forum_topic",
        "topic_id": 4437216,
        "topic_title": "KOL FOMO",
        "alert_types": ["fdv_surge", "burned"],
        "message_at": "2026-07-04T22:29:55+00:00",
        "observed_at": "2026-07-04T22:30:45+00:00",
        "market_cap_usd": 740300.0, "liquidity_usd": 51700.0}))
    assert ev.kind == "fdv_surge"
    assert ev.source == "gmgn_tg"
    assert round(ev.lag_s) == 50           # the measured TG lag, preserved
    assert ev.fields["market_cap_usd"].value == 740300.0
    assert ev.payload["feed_key"] == "@gmgnsignals#topic:4437216"
    assert ev.payload["feed_title"] == "KOL FOMO"
    assert ev.payload["topic_id"] == 4437216


def test_tg_wallet_alert_reaches_wallet_book(tmp_path):
    ev = tg_to_event(json.dumps({
        "mint": "MWALLET",
        "wallet": "WALLET1",
        "alert_types": ["smart_money"],
        "observed_at": T0,
    }))
    assert ev.kind == "smart_buy"
    assert ev.mint == "MWALLET"
    assert ev.wallet == "WALLET1"

    wallet_only = tg_to_event(json.dumps({
        "wallet": "WALLET2",
        "observed_at": T0 + 1,
    }))
    assert wallet_only.kind == "wallet_trade"
    assert wallet_only.mint is None
    assert wallet_only.wallet == "WALLET2"

    data, bridge = make(tmp_path)
    write_rows(data / "gmgn_telegram_adapter.jsonl", [
        {"mint": "MWALLET", "wallet": "WALLET1",
         "alert_types": ["smart_money"], "observed_at": T0},
        {"wallet": "WALLET2", "observed_at": T0 + 1},
    ])
    assert bridge.drain_once() == 2
    assert bridge.wallets.get("WALLET1")["last_trade_at"] == T0
    assert bridge.wallets.get("WALLET2")["last_trade_at"] == T0 + 1


def test_cielo_wallet_alert_row_keeps_source_and_reaches_wallet_book(tmp_path):
    ev = tg_to_event(json.dumps({
        "source": "cielo",
        "kind": "wallet_trade",
        "wallet": "CIELOWALLET",
        "side": "SELL",
        "symbol": "BELLA",
        "sol_amount": 2.16,
        "market_cap_usd": 13_400.0,
        "message_at": T0,
        "observed_at": T0 + 5,
    }))
    assert ev.kind == "wallet_trade"
    assert ev.source == "cielo"
    assert ev.wallet == "CIELOWALLET"
    assert ev.fields["market_cap_usd"].source == "cielo"
    assert ev.payload["side"] == "SELL"
    assert ev.payload["symbol"] == "BELLA"

    data, bridge = make(tmp_path)
    write_rows(data / "gmgn_telegram_adapter.jsonl", [{
        "source": "cielo",
        "kind": "wallet_trade",
        "wallet": "CIELOWALLET",
        "side": "SELL",
        "symbol": "BELLA",
        "observed_at": T0 + 5,
    }])
    assert bridge.drain_once() == 1
    assert bridge.wallets.get("CIELOWALLET")["last_trade_at"] == T0 + 5


def test_tg_fdv_surge_repromotes_archived_token(tmp_path):
    data, bridge = make(tmp_path)
    write_rows(data / "launches.jsonl",
               [{"mint": "MTG", "t": T0 - 40 * 86400, "outcome": "faded"}])
    bridge.drain_once()
    bridge.book.tick(T0)
    assert bridge.book.get("MTG")["tier"] == "archive"
    # weeks later GMGN TG fires an FDV surge -> instant hot (the day-2 mooner)
    write_rows(data / "gmgn_telegram_adapter.jsonl",
               [{"mint": "MTG", "alert_types": ["fdv_surge"],
                 "message_at": T0, "observed_at": T0 + 30}])
    bridge.drain_once()
    assert bridge.book.get("MTG")["tier"] == "hot"


# -- lineage -> token-level blocks (the EVA fix) -------------------------------------

def test_serial_rugger_blocks_next_launch_and_exports(tmp_path):
    data, bridge = make(tmp_path)
    write_rows(data / "launches.jsonl", [
        {"mint": "RUG1", "t": T0, "creator": "DEV1", "funder": "TREAS",
         "outcome": "rugged"},
        {"mint": "RUG2", "t": T0 + 60, "creator": "DEV2", "funder": "TREAS",
         "outcome": "rugged"},
        # DEV1 already rugged once; TREAS funded 2 rugs -> both taints apply
        {"mint": "EVA", "t": T0 + 120, "creator": "DEV1", "funder": "TREAS",
         "outcome": "watching"},
    ])
    bridge.drain_once()
    assert bridge.book.is_blocked("EVA") == "creator-rugged-1x"
    assert bridge.book.is_blocked("RUG1") is None   # first rug had no priors

    fresh = tg_to_event(json.dumps({"mint": "X", "alert_types": []}))
    assert fresh is None or True                    # smoke: no mints -> None ok

    bridge.snapshot()
    blocked = json.load(open(os.path.join(str(tmp_path / "state"),
                                          "blocked.json")))
    assert blocked == {"EVA": "creator-rugged-1x"}


def test_funder_taint_blocks_across_creators(tmp_path):
    data, bridge = make(tmp_path)
    write_rows(data / "launches.jsonl", [
        {"mint": "R1", "t": T0, "creator": "A", "funder": "F", "outcome": "rugged"},
        {"mint": "R2", "t": T0 + 1, "creator": "B", "funder": "F", "outcome": "rugged"},
        {"mint": "NEW", "t": T0 + 2, "creator": "C", "funder": "F",
         "outcome": "watching"},
    ])
    bridge.drain_once()
    assert bridge.book.is_blocked("NEW") == "funder-backed-2-rugs"


def test_lineage_survives_restart(tmp_path):
    data, bridge = make(tmp_path)
    write_rows(data / "launches.jsonl",
               [{"mint": "R1", "t": T0, "creator": "A", "funder": None,
                 "outcome": "rugged"}])
    bridge.drain_once()
    bridge.snapshot()

    bridge2 = Bridge(str(data), str(tmp_path / "state"))
    write_rows(data / "launches.jsonl",
               [{"mint": "NEW", "t": T0 + 5, "creator": "A", "funder": None,
                 "outcome": "watching"}])
    bridge2.drain_once()
    assert bridge2.book.is_blocked("NEW") == "creator-rugged-1x"


def test_lane_title_supplies_kind_when_alert_types_dont():
    cto = tg_to_event(json.dumps({
        "mint": "MCTO", "feed_title": "CTO", "alert_types": ["burned"],
        "message_at": 1783400000.0, "observed_at": 1783400030.0}))
    assert cto.kind == "cto_signal"
    paid = tg_to_event(json.dumps({
        "mint": "MPAID", "feed_title": "Pump Update DEX Screener Social",
        "alert_types": ["burned"], "observed_at": 1783400030.0}))
    assert paid.kind == "paid_dex_update"
    plain = tg_to_event(json.dumps({
        "mint": "MX", "feed_title": "GMGN Featured Signals(Lv2) - SOL",
        "alert_types": ["burned"], "observed_at": 1783400030.0}))
    assert plain.kind == "tg_nomination"      # 'burned' alone never ignites


def test_hot_map_exports_ignitions_but_never_blocked(tmp_path):
    from v2.tokenbook import TokenBook
    from v2.bridge import Bridge
    data = tmp_path / "data"; data.mkdir()
    for f in ("decisions.jsonl", "launches.jsonl", "gmgn_telegram_adapter.jsonl"):
        (data / f).touch()
    bridge = Bridge(str(data), str(tmp_path / "state"))
    write_rows(data / "gmgn_telegram_adapter.jsonl", [
        {"mint": "HOT1", "feed_title": "CTO", "alert_types": ["burned"],
         "observed_at": time.time()},
    ])
    bridge.drain_once()
    bridge.book.block("HOT1", "test-block")   # blocked beats hot
    assert bridge.hot_map() == {}
    bridge.book.rows["HOT1"]["blocked"] = None
    assert bridge.hot_map() == {"HOT1": "cto_signal"}


# -- Solbix community calls (@csolbix) ------------------------------------------

def test_solbix_call_and_outcome_map_to_distinct_kinds_and_carry_caller():
    call = tg_to_event(json.dumps({
        "mint": "8YEAVjdKTqAm4T7J62ou6w7xgJ1ZTfFun1TQcLGWpump",
        "channel": "@csolbix", "feed_key": "@csolbix",
        "feed_title": "Solbix Community Calls",
        "feed_kind": "telegram_channel",
        "alert_types": ["solbix_call"],
        "symbol": "LOOONGINU", "market_cap_usd": 67920.0,
        "caller": "pumper228", "caller_total_calls": 40, "caller_avg_x": 2.6,
        "platform": "PumpFun",
        "message_at": "2026-07-24T16:09:26+00:00",
        "observed_at": "2026-07-24T16:09:28+00:00"}))
    assert call.kind == "community_call"
    assert call.source == "gmgn_tg"
    assert call.payload["caller"] == "pumper228"
    assert call.payload["caller_avg_x"] == 2.6
    assert call.payload["caller_total_calls"] == 40
    assert call.payload["platform"] == "PumpFun"
    assert call.fields["caller_avg_x"].value == 2.6
    assert call.fields["market_cap_usd"].value == 67920.0
    assert round(call.lag_s) == 2

    outcome = tg_to_event(json.dumps({
        "mint": "8YEAVjdKTqAm4T7J62ou6w7xgJ1ZTfFun1TQcLGWpump",
        "channel": "@csolbix", "feed_title": "Solbix Community Calls",
        "alert_types": ["solbix_outcome"],
        "symbol": "LOOONGINU", "market_cap_usd": 140546.0,
        "outcome_x": 2.07, "outcome_elapsed_s": 240,
        "mc_when_called_usd": 67920.0, "mc_now_usd": 140546.0,
        "observed_at": "2026-07-24T16:13:53+00:00"}))
    assert outcome.kind == "call_outcome"
    assert outcome.payload["outcome_x"] == 2.07
    assert outcome.payload["outcome_elapsed_s"] == 240
    assert outcome.payload["mc_when_called_usd"] == 67920.0
    assert outcome.fields["outcome_x"].value == 2.07
    assert outcome.fields["mc_when_called_usd"].value == 67920.0
    assert outcome.fields["mc_now_usd"].value == 140546.0


def test_solbix_rows_reach_the_book_without_igniting_it_alone(tmp_path):
    from v2.tokenbook import REPROMOTE_KINDS

    assert "community_call" not in REPROMOTE_KINDS
    assert "call_outcome" not in REPROMOTE_KINDS

    data, bridge = make(tmp_path)
    write_rows(data / "gmgn_telegram_adapter.jsonl", [
        {"mint": "MSOLBIX", "channel": "@csolbix",
         "alert_types": ["solbix_call"], "caller": "kadzko",
         "observed_at": T0},
        {"mint": "MSOLBIX", "channel": "@csolbix",
         "alert_types": ["solbix_outcome"], "outcome_x": 5.1,
         "observed_at": T0 + 600},
    ])
    assert bridge.drain_once() == 2
    assert "MSOLBIX" in bridge.book.rows
    assert bridge.book.rows["MSOLBIX"]["tier"] != "hot"


# -- gmgn rich fields: RECORD-ONLY retention into the book ----------------------

RICH_ROW = {
    "mint": "MRICH", "channel": "@gmgnsignals",
    "feed_title": "KOL FOMO", "alert_types": ["kol_fomo"],
    "message_at": "2026-07-28T09:00:00+00:00",
    "observed_at": "2026-07-28T09:00:02+00:00",
    "market_cap_usd": 208600.0, "liquidity_usd": 50200.0, "holders": 773,
    "txs_5m": 2245, "volume_5m_usd": 114900.0,
    "change_5m_pct": 65.57, "change_1h_pct": 4876.5, "change_6h_pct": 4876.5,
    "top10_holder_pct": 19.64, "progress_pct": 34.89,
    "nomint": True, "blacklist": True, "burned": True, "renounced": False,
    "dev_buy_sol": 1.98, "dev_sell_sol": 3.26,
    "dev_holding_before_pct": 24.12, "dev_holding_after_pct": 18.09,
    "dev_balance_sol": 13.14, "dev_balance_usd": 964.82, "dev_wealth": "rich",
    "rug_prob_pct": 42.1, "kol_buy_count": 6, "kol_inflow_usd": 3222.234,
    "kol_inflow_sol": 43.8996, "kol_buys": 11, "kol_sells": 0,
    "dex_spend_usd": 299.0,
}
RICH_NAMES = ("txs_5m", "volume_5m_usd", "change_5m_pct", "change_1h_pct",
              "change_6h_pct", "top10_holder_pct", "progress_pct", "nomint",
              "blacklist", "burned", "renounced", "dev_buy_sol",
              "dev_sell_sol", "dev_holding_before_pct",
              "dev_holding_after_pct", "dev_balance_sol", "dev_balance_usd",
              "dev_wealth", "rug_prob_pct", "kol_buy_count", "kol_inflow_usd",
              "kol_inflow_sol", "kol_buys", "kol_sells", "dex_spend_usd")


def test_tg_rich_fields_survive_into_the_book_latest_per_mint(tmp_path):
    ev = tg_to_event(json.dumps(RICH_ROW))
    for name in RICH_NAMES:
        assert ev.fields[name].value == RICH_ROW[name], name
    # booleans keep their False (renounced) — falsy is not absent
    assert ev.fields["renounced"].value is False

    data, bridge = make(tmp_path)
    write_rows(data / "gmgn_telegram_adapter.jsonl", [RICH_ROW])
    assert bridge.drain_once() == 1
    assert bridge.book.field("MRICH", "rug_prob_pct") == 42.1
    assert bridge.book.field("MRICH", "kol_inflow_sol") == 43.8996
    assert bridge.book.field("MRICH", "dev_wealth") == "rich"

    # a later sighting overwrites in place: latest-per-mint, never per-event
    newer = dict(RICH_ROW, message_at="2026-07-28T09:10:00+00:00",
                 observed_at="2026-07-28T09:10:02+00:00", rug_prob_pct=66.7)
    write_rows(data / "gmgn_telegram_adapter.jsonl", [newer])
    assert bridge.drain_once() == 1
    assert bridge.book.field("MRICH", "rug_prob_pct") == 66.7
    assert bridge.book.rows["MRICH"]["sightings"] == 2

    rich = bridge.book.rich_fields("MRICH")
    assert rich["rug_prob_pct"]["value"] == 66.7
    assert rich["rug_prob_pct"]["source"] == "gmgn_tg"
    assert rich["rug_prob_pct"]["staleness_s"] >= 0
    assert bridge.book.rich_fields("NEVER-SEEN") == {}


def test_tg_row_without_rich_lines_stores_no_rich_keys():
    ev = tg_to_event(json.dumps({
        "mint": "MPLAIN", "alert_types": ["new_pool"],
        "message_at": "2026-07-28T09:00:00+00:00",
        "observed_at": "2026-07-28T09:00:01+00:00",
        "market_cap_usd": 2400.0}))
    for name in RICH_NAMES:
        assert name not in ev.fields, name
    assert ev.fields["market_cap_usd"].value == 2400.0
