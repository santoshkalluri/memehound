from v2.contract import Event, make_fields
from v2.spine import Spine
from v2.tokenbook import ARCHIVE, COLD, HOT, WARM, TokenBook

T0 = 1_783_400_000.0


def ev(kind="pair_market", source="dexscreener", t=T0, mint="MINTA", **fields):
    return Event(kind=kind, source=source, observed_at=t, mint=mint,
                 fields=make_fields(source, seen_at=t, **fields))


def test_new_mint_enters_warm_and_fields_merge():
    book = TokenBook()
    book.on_event(ev(price_usd=1.0, liq_usd=5000))
    book.on_event(ev(source="gmgn_tg", t=T0 + 10, price_usd=99.0))
    row = book.get("MINTA")
    assert row["tier"] == WARM
    assert book.field("MINTA", "price_usd") == 1.0   # provenance holds
    assert book.staleness("MINTA", "price_usd", now=T0 + 60) == 60


def test_repromote_kind_sends_hot():
    book = TokenBook()
    book.on_event(ev())
    book.on_event(ev(kind="cto_signal", source="gmgn_tg", t=T0 + 50))
    assert book.get("MINTA")["tier"] == HOT
    assert book.get("MINTA")["promoted_reason"] == "cto_signal"


def test_source_overlap_promotes():
    book = TokenBook()
    for i, src in enumerate(["dexscreener", "gecko", "gmgn_tg"]):
        book.on_event(ev(source=src, t=T0 + i))
    assert book.get("MINTA")["tier"] == HOT
    assert book.get("MINTA")["promoted_reason"] == "source-overlap"


def test_tick_demotes_but_never_deletes():
    book = TokenBook()
    book.on_event(ev())
    book.promote("MINTA", HOT, "test", now=T0)
    book.tick(now=T0 + 7 * 3600)          # hot -> warm after 6h idle
    assert book.get("MINTA")["tier"] == WARM
    book.tick(now=T0 + 26 * 3600)
    assert book.get("MINTA")["tier"] == COLD
    book.tick(now=T0 + 9 * 86400)
    assert book.get("MINTA")["tier"] == ARCHIVE
    assert "MINTA" in book.rows            # the party rule: never forget


def test_archived_token_reignites_to_hot():
    """The day-2 mooner: archived, then a smart buy re-promotes instantly."""
    book = TokenBook()
    book.on_event(ev())
    book.tick(now=T0 + 30 * 86400)
    assert book.get("MINTA")["tier"] == ARCHIVE
    book.on_event(ev(kind="smart_buy", source="own_ws", t=T0 + 31 * 86400))
    assert book.get("MINTA")["tier"] == HOT


def test_token_level_block_shared_by_every_buy_path():
    book = TokenBook()
    book.block("EVA", "funder-backed-492-rugs")
    assert book.is_blocked("EVA") == "funder-backed-492-rugs"
    assert book.is_blocked("MINTA") is None


def test_snapshot_roundtrip_and_torn_tail(tmp_path):
    path = str(tmp_path / "tokenbook.jsonl")
    book = TokenBook()
    book.on_event(ev(price_usd=1.0))
    book.block("EVA", "lineage")
    book.save(path)
    with open(path, "a") as fh:
        fh.write('{"mint":"TORN')          # crash mid-append elsewhere
    loaded = TokenBook.load(path)
    assert loaded.field("MINTA", "price_usd") == 1.0
    assert loaded.is_blocked("EVA") == "lineage"


def test_rebuild_from_spine_journal_matches_live(tmp_path):
    """Battle-test protocol: Books must be reconstructible from the journal."""
    journal = str(tmp_path / "j.jsonl")
    sp = Spine(journal_path=journal)
    live = TokenBook()
    sp.subscribe(live.on_event)
    sp.ingest(ev(price_usd=1.0))
    sp.ingest(ev(kind="fdv_surge", source="gmgn_tg", t=T0 + 5))
    sp.ingest(ev(source="gecko", t=T0 + 9, liq_usd=777))
    sp.close()

    rebuilt = TokenBook()
    replay_spine = Spine()
    replay_spine.subscribe(rebuilt.on_event)
    for e in Spine.replay(journal):
        replay_spine.ingest(e)

    a, b = live.get("MINTA"), rebuilt.get("MINTA")
    assert a["tier"] == b["tier"] == "hot"
    assert live.field("MINTA", "liq_usd") == rebuilt.field("MINTA", "liq_usd")
    assert a["sources"] == b["sources"]
