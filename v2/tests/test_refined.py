import json
import time

from v2.contract import Event, make_fields
from v2.refined import (
    RefinedBook,
    append_refined_run_log,
    event_from_ag_row,
    event_from_tg_line,
    read_ag,
    read_tg,
    write_refined_signals,
)


T0 = time.time() - 120


def ev(kind, source, mint="MINT111111111111111111111111111111111111", t=T0,
       wallet=None, **payload):
    return Event(kind=kind, source=source, observed_at=t, source_time=t,
                 mint=mint, wallet=wallet,
                 fields=make_fields(source, seen_at=t,
                                    market_cap_usd=payload.pop("mcap", None)),
                 payload=payload)


def test_repeated_rows_become_evidence_not_duplicate_signals():
    book = RefinedBook()

    book.ingest(ev("kol_buy", "gmgn_tg", feed_key="@gmgnsignals",
                   source_key="tg:1", mcap=10000))
    book.ingest(ev("kol_buy", "gmgn_tg", t=T0 + 1,
                   feed_key="@gmgnsignals", source_key="tg:2", mcap=12000))
    book.ingest(ev("wallet_trade", "gmgn_direct", t=T0 + 2,
                   wallet="Wallet111111111111111111111111111111111",
                   source_key="gmgn_direct:tx1"))

    rows = book.signals()

    assert len(rows) == 1
    row = rows[0].to_dict()
    assert row["sighting_count"] == 3
    assert row["source_counts"] == {"gmgn_tg": 2, "gmgn_direct": 1}
    assert row["source_families"] == ["gmgn_tg", "gmgn_direct"]
    assert row["wallet_confirmation"] is True
    assert row["best_source"] == "gmgn_tg"
    assert row["bot_action"] == "scan_candidate"
    assert len(row["evidence"]) == 3


def test_exact_source_key_duplicate_is_ignored():
    book = RefinedBook()

    book.ingest(ev("kol_buy", "gmgn_tg", feed_key="@gmgnsignals",
                   source_key="tg:same"))
    book.ingest(ev("kol_buy", "gmgn_tg", t=T0 + 1,
                   feed_key="@gmgnsignals", source_key="tg:same"))

    row = book.signals()[0].to_dict()

    assert row["sighting_count"] == 1
    assert row["source_counts"] == {"gmgn_tg": 1}
    assert row["raw_refs"] == ["tg:same"]


def test_tg_jsonl_parser_preserves_source_key_for_raw_refs():
    line = json.dumps({
        "mint": "MINT555555555555555555555555555555555555",
        "alert_types": ["kol_fomo"],
        "feed_key": "@gmgnsignals",
        "source_key": "tg:raw-ref",
    })

    book = RefinedBook()
    book.ingest(event_from_tg_line(line))
    row = book.signals()[0].to_dict()

    assert row["raw_refs"] == ["tg:raw-ref"]
    assert row["evidence"][0]["raw_ref"] == "tg:raw-ref"


def test_evidence_limit_keeps_counts_when_sample_is_truncated():
    book = RefinedBook(evidence_limit=2)

    for i in range(4):
        book.ingest(ev("kol_buy", "gmgn_tg", t=T0 + i,
                       feed_key="@gmgnsignals", source_key=f"tg:{i}"))

    row = book.signals()[0].to_dict()

    assert row["sighting_count"] == 4
    assert row["source_counts"] == {"gmgn_tg": 4}
    assert len(row["evidence"]) == 2
    assert row["raw_refs"] == ["tg:0", "tg:1"]
    assert row["evidence_truncated_count"] == 2


def test_archive_sources_do_not_promote_alone():
    book = RefinedBook()
    ag = event_from_ag_row({
        "mint": "MINT222222222222222222222222222222222222",
        "alert_type": "new_mints",
        "channel_role": "new-mints",
        "message_at": "2026-08-03T00:00:00Z",
        "observed_at": "2026-08-03T00:00:01Z",
        "telegram_message_id": 44,
    })

    book.ingest(ag)
    row = book.signals()[0].to_dict()

    assert row["bot_action"] == "archive_only"
    assert row["best_source"] == "ag:new-mints"
    assert row["source_quality"] == "archive"
    assert row["nomination_allowed"] is False


def test_ag_gradable_but_not_nominatable_does_not_scan():
    book = RefinedBook()
    ag = event_from_ag_row({
        "mint": "MINT666666666666666666666666666666666666",
        "alert_type": "bonded",
        "channel_role": "new-pools",
        "message_at": "2026-08-03T00:00:00Z",
        "observed_at": "2026-08-03T00:00:01Z",
        "source_key": "ag:bonded:1",
    })

    book.ingest(ag)
    row = book.signals()[0].to_dict()

    assert row["best_source"] == "ag:gradable"
    assert row["source_quality"] == "weak"
    assert row["nomination_allowed"] is False
    assert row["bot_action"] == "archive_only"


def test_ag_god_mode_sm_fomo_uses_existing_normalization():
    book = RefinedBook()
    ag = event_from_ag_row({
        "mint": "MINT777777777777777777777777777777777777",
        "alert_type": "god_mode_sm",
        "channel_role": "god-mode",
        "raw": "card body with #SM_FOMO_BUY marker",
        "t": T0 + 5,
        "mcap": 7777,
        "source_key": "ag:god:1",
    })

    book.ingest(ag)
    row = book.signals()[0].to_dict()

    assert row["best_source"] == "ag:curated"
    assert row["nomination_allowed"] is True
    assert row["fields"]["market_cap_usd"]["value"] == 7777
    assert row["first_seen_at"] == T0 + 5


def test_ag_same_source_key_edit_can_update_market_cap():
    book = RefinedBook()
    first = event_from_ag_row({
        "mint": "MINT888888888888888888888888888888888888",
        "alert_type": "fomo",
        "t": T0,
        "mcap": 10000,
        "source_key": "ag:fomo:edit",
    })
    edit = event_from_ag_row({
        "mint": "MINT888888888888888888888888888888888888",
        "alert_type": "fomo",
        "t": T0 + 60,
        "mcap": 40000,
        "source_key": "ag:fomo:edit",
    })

    assert book.ingest(first) is True
    assert book.ingest(edit) is True
    row = book.signals()[0].to_dict()

    assert row["sighting_count"] == 2
    assert row["fields"]["market_cap_usd"]["value"] == 40000
    assert row["evidence_truncated_count"] == 0


def test_wallet_confirmation_does_not_depend_on_evidence_sample():
    book = RefinedBook(evidence_limit=2)

    for i in range(2):
        book.ingest(ev("tg_nomination", "gmgn_tg", t=T0 + i,
                       feed_key="@gmgnsignalsol", source_key=f"dead:{i}"))
    book.ingest(ev("wallet_trade", "cielo", t=T0 + 3,
                   wallet="Wallet444444444444444444444444444444444",
                   source_key="cielo:late"))

    row = book.signals()[0].to_dict()

    assert row["source_counts"] == {"gmgnsignalsol": 2, "cielo": 1}
    assert row["wallet_confirmation"] is True
    assert row["bot_action"] == "watch_only"
    assert row["evidence_truncated_count"] == 1


def test_recent_readers_stop_before_old_history(tmp_path):
    tg = tmp_path / "gmgn_telegram_adapter.jsonl"
    ag = tmp_path / "ag-alerts.jsonl"
    tg.write_text(
        json.dumps({"mint": "OLDTG", "observed_at": T0,
                    "source_key": "tg:old"}) + "\n" +
        json.dumps({"mint": "NEWTG", "observed_at": T0 + 30,
                    "source_key": "tg:new"}) + "\n",
        encoding="utf-8",
    )
    ag.write_text(
        json.dumps({"mint": "OLDAG", "t": T0, "source_key": "ag:old",
                    "alert_type": "fomo"}) + "\n" +
        json.dumps({"mint": "NEWAG", "t": T0 + 30, "source_key": "ag:new",
                    "alert_type": "fomo"}) + "\n",
        encoding="utf-8",
    )

    assert [e.mint for e in read_tg(tg, since_at=T0 + 10)] == ["NEWTG"]
    assert [e.mint for e in read_ag(ag, since_at=T0 + 10)] == ["NEWAG"]


def test_since_filter_keeps_shadow_artifact_recent():
    book = RefinedBook(since_at=T0 + 10)

    assert book.ingest(ev("kol_buy", "gmgn_tg", t=T0,
                          feed_key="@gmgnsignals", source_key="old")) is False
    assert book.ingest(ev("kol_buy", "gmgn_tg", t=T0 + 11,
                          feed_key="@gmgnsignals", source_key="new")) is True

    assert [row.mint for row in book.signals()] == [
        "MINT111111111111111111111111111111111111"
    ]
    assert book.signals()[0].to_dict()["raw_refs"] == ["new"]


def test_dead_and_wallet_sources_are_not_counted_as_primary_telegram():
    book = RefinedBook()

    book.ingest(ev("tg_nomination", "gmgn_tg",
                   feed_key="@gmgnsignalsol", source_key="tg:dead"))
    book.ingest(ev("wallet_trade", "cielo", t=T0 + 3,
                   wallet="Wallet222222222222222222222222222222222",
                   source_key="cielo:99"))

    row = book.signals()[0].to_dict()

    assert row["telegram_primary"] is False
    assert row["wallet_confirmation"] is True
    assert row["source_counts"] == {"gmgnsignalsol": 1, "cielo": 1}
    assert row["bot_action"] == "watch_only"


def test_refined_writer_is_shadow_artifact_only(tmp_path):
    book = RefinedBook()
    book.ingest(ev("cto_signal", "gmgn_tg",
                   feed_key="@gmgnsignals", source_key="tg:3"))
    out = tmp_path / "refined-signals.jsonl"

    write_refined_signals(book.signals(), out)

    lines = out.read_text().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["raw_refs"] == ["tg:3"]
    # The written table is EVIDENCE ONLY. bot_action/nomination_allowed are a
    # policy opinion about whether to act, which the owner did not ask the
    # consolidation table to carry -- a reader must not be able to mistake one
    # for the other. The policy still exists on the object (asserted below) so
    # it can be restored deliberately.
    for key in ("bot_action", "nomination_allowed"):
        assert key not in row
    assert book.signals()[0].bot_action == "scan_candidate"


def test_refined_writer_can_emit_verdicts_when_asked(tmp_path):
    book = RefinedBook()
    book.ingest(ev("cto_signal", "gmgn_tg",
                   feed_key="@gmgnsignals", source_key="tg:3"))
    out = tmp_path / "refined-signals.jsonl"

    write_refined_signals(book.signals(), out, verdicts=True)

    row = json.loads(out.read_text().splitlines()[0])
    assert row["bot_action"] == "scan_candidate"
    assert row["nomination_allowed"] is True


def test_refined_run_log_records_shadow_rebuild_proof(tmp_path):
    out = tmp_path / "refined-signals.jsonl"
    out.write_text('{"mint":"M"}\n', encoding="utf-8")
    log = tmp_path / "refined-signals-runs.jsonl"

    append_refined_run_log(log, out=out, signals=1, started_at=123.0)

    row = json.loads(log.read_text(encoding="utf-8"))
    assert row["out"] == str(out)
    assert row["signals"] == 1
    assert row["bytes"] == out.stat().st_size
    assert row["shadow_only"] is True
    assert row["started_at"] == 123.0


def test_refined_layer_is_not_wired_into_live_bot():
    import pathlib

    root = pathlib.Path(".")
    needle_patterns = ("v2.refined", "refined-signals.jsonl", "refined.py")
    search_roots = [root / "memehound", root / "v2", root / "systemd", root / "pyproject.toml"]
    allowed = {
        pathlib.Path("v2/refined.py"),
        pathlib.Path("v2/tests/test_refined.py"),
        # the shadow job's own schedule — repo mirrors installed units since
        # 2026-08-03; a standalone nightly timer is not bot wiring
        pathlib.Path("systemd/memehound-refined-signals.service"),
        pathlib.Path("systemd/memehound-refined-signals.timer"),
    }
    hits = []
    for search_root in search_roots:
        paths = [search_root] if search_root.is_file() else search_root.rglob("*")
        for path in paths:
            if (not path.is_file() or path in allowed or ".bak-" in path.name
                    or "__pycache__" in path.parts or path.suffix == ".pyc"):
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for needle in needle_patterns:
                if needle in text:
                    hits.append((str(path), needle))
    assert hits == []
