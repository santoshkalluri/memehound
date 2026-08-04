"""agbook: first-capture-wins, freebie grading, god-mode split, report."""
import json
import time

import pytest

from memehound import agbook
from memehound.agbook import AgBook, CHECKPOINTS, Tail, classify

MINT = "GB68eELgf864" + "x" * 0 + "1" * 32
MINT = MINT[:44]


class FakePrices:
    def __init__(self, table=None):
        self.table = table or {}
        self.calls = []

    def fetch(self, mints):
        self.calls.append(list(mints))
        return {m: self.table[m] for m in mints if m in self.table}


@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setattr(agbook, "DATA", tmp_path)
    monkeypatch.setattr(agbook, "ALERTS", tmp_path / "ag-alerts.jsonl")
    monkeypatch.setattr(agbook, "MARKS", tmp_path / "ag-marks.jsonl")
    monkeypatch.setattr(agbook, "BOOK", tmp_path / "ag-book.json")
    monkeypatch.setattr(agbook, "STATE", tmp_path / "agbook-state.json")
    db = tmp_path / "memehound.db"
    import sqlite3
    con = sqlite3.connect(db)
    con.execute("create table events (t real, mint text, decision text, "
                "reason text)")
    con.commit()
    con.close()
    b = AgBook(prices=FakePrices(),
               events_db=db, ledger=tmp_path / "ledger.jsonl")
    return b


def row(key="AG SOL God Mode:1", t=1000.0, mint=MINT, mcap=10000.0, **kw):
    d = {"source_key": key, "t": t, "mint": mint, "mcap": mcap,
         "alert_type": "kyc_freshy_buy", "channel": "smart-tracker",
         "raw": "Freshy buy", "symbol": "TT"}
    d.update(kw)
    return d


def test_classify_splits_god_mode_ping_from_single_buys():
    ping = {"alert_type": "god_mode_sm", "raw": "x #SM_FOMO_BUY y SM:3"}
    solo = {"alert_type": "god_mode_sm", "raw": "Gake \U0001f9e0 buy on X"}
    assert classify(ping) == "god_mode_sm_fomo"
    assert classify(solo) == "sm_buy"
    assert classify({"alert_type": "new_mints", "raw": ""}) is None
    assert classify({"alert_type": "1", "raw": ""}) is None


def test_first_capture_wins_and_edits_become_freebies(book):
    book.ingest(row(t=1000.0, mcap=10000.0))
    book.ingest(row(t=1900.0, mcap=25000.0))   # edit: mcap changed
    book.ingest(row(t=1950.0, mcap=25000.0))   # re-read: unchanged, ignored
    assert len(book.calls) == 1
    call = next(iter(book.calls.values()))
    assert call["t0"] == 1000.0 and call["mcap0"] == 10000.0
    assert call["freebies"] == [[900.0, 25000.0]]


def test_invalid_mint_or_sell_types_not_graded(book):
    book.ingest(row(key="k1", mint="short"))
    book.ingest(row(key="k2", alert_type="freshy_sell"))
    book.ingest(row(key="k3", alert_type="new_mints"))
    assert book.calls == {}


def test_mintless_call_rescued_by_late_enrichment(book):
    # 18%-loss fix (audit 07-31): first capture has no mint; the
    # collector's enrichment brings it ~21 min later — far past the
    # stale guard. The call must survive with first-capture t0/stats.
    book.ingest(row(key="k9", mint="", t=1000.0, mcap=10000.0))
    assert book.calls == {} and "k9" in book.mintless
    book.ingest(row(key="k9", mint=MINT, t=1000.0 + 1260,
                    mcap=99999.0))  # later stats must NOT win
    assert "k9" in book.calls and "k9" not in book.mintless
    call = book.calls["k9"]
    assert call["t0"] == 1000.0 and call["mcap0"] == 10000.0
    assert call["mint"] == MINT


def test_stale_backfill_capture_skipped(book):
    import datetime
    old = datetime.datetime.fromtimestamp(
        0, datetime.timezone.utc) + datetime.timedelta(seconds=100)
    book.ingest(row(t=5000.0, message_at=old.isoformat()))
    assert book.calls == {}


def test_freebie_used_before_fetch(book):
    book.ingest(row(t=1000.0, mcap=10000.0))
    book.ingest(row(t=1000.0 + 950, mcap=18000.0))  # within p15 band
    book.sweep(now=1000.0 + CHECKPOINTS["p15"] + 1)
    call = next(iter(book.calls.values()))
    assert call["cks"]["p15"] == 18000.0
    assert book.prices.calls == []  # no lookup spent


def test_full_grade_and_mark(book):
    book.prices.table = {MINT: 30000.0}
    book.ingest(row(t=1000.0, mcap=10000.0))
    for ck in ("p15", "p60", "p240"):  # sweep near each checkpoint
        book.sweep(now=1000.0 + CHECKPOINTS[ck] + 1)
    marks = [json.loads(l) for l in open(agbook.MARKS)]
    assert len(marks) == 1
    m = marks[0]
    assert m["kind"] == "ag:kyc_freshy_buy"
    assert m["x240"] == 3.0 and m["x15"] == 3.0
    assert m["seen_before"] is False
    book2 = json.loads(open(agbook.BOOK).read())
    assert book2["kinds"]["ag:kyc_freshy_buy"]["n"] == 1


def test_no_pair_stays_none_never_zero(book):
    book.prices.table = {}
    book.ingest(row(t=1000.0, mcap=10000.0))
    t_final = 1000.0 + CHECKPOINTS["p240"] + agbook.FINAL_GRACE_S + 1
    book.sweep(now=t_final)
    marks = [json.loads(l) for l in open(agbook.MARKS)]
    assert marks[0]["x240"] is None and marks[0]["p240"] is None


def test_stale_checkpoint_never_gets_todays_price(book):
    # a call whose p15 window is long gone must NOT get a live price
    # stamped into it — that would be look-ahead pollution
    book.prices.table = {MINT: 99000.0}
    book.ingest(row(t=1000.0, mcap=10000.0))
    book.sweep(now=1000.0 + 6 * 3600)  # first sweep 6h after the call
    marks = [json.loads(l) for l in open(agbook.MARKS)]
    m = marks[0]
    assert m["p15"] is None and m["p60"] is None
    assert m["p240"] is None  # 6h is past p240's late window too


def test_bot_context_seen_and_refused(book, tmp_path):
    import sqlite3
    con = sqlite3.connect(book.events_db)
    con.execute("insert into events values (500.0, ?, 'reject', "
                "'low-liquidity')", (MINT,))
    con.commit()
    con.close()
    (tmp_path / "ledger.jsonl").write_text(
        json.dumps({"mint": MINT, "kind": "open", "t": 600.0}) + "\n")
    book.prices.table = {MINT: 5000.0}
    book.ingest(row(t=1000.0, mcap=10000.0))
    book.sweep(now=1000.0 + CHECKPOINTS["p240"] + 1)
    m = json.loads(open(agbook.MARKS).read())
    assert m["seen_before"] is True
    assert m["last_refusal"] == "low-liquidity"
    assert m["traded_before"] is True and m["traded_after"] is False
    assert m["our_lead_min"] == pytest.approx(8.3, abs=0.1)


def test_state_roundtrip_survives_restart(book):
    book.ingest(row(t=time.time()))
    book.save()
    b2 = AgBook(prices=FakePrices(), events_db=book.events_db,
                ledger=agbook.LEDGER)
    b2.load()
    assert len(b2.calls) == 1
    assert set(b2.seen) == set(book.seen)


def test_tail_handles_partial_line_and_offset(tmp_path):
    p = tmp_path / "f.jsonl"
    p.write_text('{"a": 1}\n{"b": 2')
    t = Tail(p)
    assert [r for r in t.read()] == [{"a": 1}]
    with open(p, "a") as f:
        f.write('}\n')
    assert [r for r in t.read()] == [{"b": 2}]


def test_nominator_skips_backlog_then_feeds_fresh(tmp_path):
    p = tmp_path / "ag.jsonl"
    old = row(key="k0", alert_type="kyc_freshy_buy")
    p.write_text(json.dumps(old) + "\n")
    nom = agbook.AgNominator(p)
    assert nom.mints() == []          # first call arms at file end
    assert nom.mints() == []          # backlog never nominated
    with open(p, "a") as f:
        f.write(json.dumps(row(key="k1", alert_type="kyc_freshy_buy")) + "\n")
        f.write(json.dumps(row(key="k2", alert_type="freshy_sell")) + "\n")
        f.write(json.dumps(row(key="k3", alert_type="new_mints")) + "\n")
    assert nom.mints() == [MINT]      # curated only, deduped
    with open(p, "a") as f:
        f.write(json.dumps(row(key="k4", alert_type="convinced_swap")) + "\n")
    assert nom.mints() == []          # same mint inside cooldown


def test_nominator_fail_safe_on_missing_file(tmp_path):
    nom = agbook.AgNominator(tmp_path / "nope.jsonl")
    assert nom.mints() == []
    assert nom.mints() == []


def test_scanner_hook_adds_ag_mints():
    from memehound.scanner import Scanner
    assert hasattr(Scanner, "__init__")
    import inspect
    src = inspect.getsource(Scanner)
    assert "ag_nominate" in src and '"ag-alert"' in src


def test_win_bucketing():
    assert AgBook._bucket(None) == "wp:none"
    assert AgBook._bucket(5) == "wp:<20"
    assert AgBook._bucket(30) == "wp:20-50"
    assert AgBook._bucket(70) == "wp:50+"


def test_prices_deepest_pool_wins_over_dust_print():
    """A $73 frozen dust pair implying $100M must never out-vote the real
    deep pool (main-bot dust-pair doctrine, 04ac3ae). h24 volume breaks
    zero-liquidity ties."""
    from memehound.agbook import Prices

    out, depth = {}, {}
    Prices.absorb([
        {"baseToken": {"address": MINT}, "marketCap": 100_000_000,
         "liquidity": {"usd": 73}, "volume": {"h24": 0}},
        {"baseToken": {"address": MINT}, "marketCap": 50_000,
         "liquidity": {"usd": 40_000}, "volume": {"h24": 9_000}},
    ], out, depth)
    assert out[MINT] == 50_000
    # zero-liq tie: volume decides
    m2 = "2" * 40
    Prices.absorb([
        {"baseToken": {"address": m2}, "fdv": 9_999_999,
         "liquidity": {"usd": 0}, "volume": {"h24": 1}},
        {"baseToken": {"address": m2}, "fdv": 30_000,
         "liquidity": {"usd": 0}, "volume": {"h24": 5_000}},
    ], out, depth)
    assert out[m2] == 30_000


def test_finalize_flags_impossible_print_as_suspect(book):
    """>50x inside the 4h window = px_suspect, flagged never dropped."""
    book.ingest(row(key="k1", t=1000.0, mcap=10_000.0))
    book.prices.table = {MINT: 10_000_000.0}   # 1000x "print"
    book.sweep(now=1000.0 + 14400 + 10)
    mark = json.loads(
        (agbook.MARKS).read_text().strip().splitlines()[-1])
    assert mark["px_suspect"] is True
    assert mark["x240"] == 1000.0              # numbers kept for review
    # a sane 2x never gets the flag
    book.ingest(row(key="k2", t=2000.0, mint="3" * 40, mcap=10_000.0))
    book.prices.table = {"3" * 40: 20_000.0}
    book.sweep(now=2000.0 + 14400 + 10)
    mark2 = json.loads(
        (agbook.MARKS).read_text().strip().splitlines()[-1])
    assert "px_suspect" not in mark2


def test_repair_pass_flags_history_and_book_excludes_suspects(book):
    """One-shot repair stamps px_suspect on historical corrupt prints;
    the regenerated book counts them but excludes them from price stats."""
    poisoned = {"kind": "ag:bonded", "mint": MINT, "t0": 1.0,
                "x15": 400.0, "x60": 2578.0, "x240": 500.0,
                "mcap0": 36_000}
    clean = {"kind": "ag:bonded", "mint": "4" * 40, "t0": 2.0,
             "x15": 1.1, "x60": 1.6, "x240": 2.1, "mcap0": 50_000}
    with open(agbook.MARKS, "w", encoding="utf-8") as f:
        f.write(json.dumps(poisoned) + "\n" + json.dumps(clean) + "\n")
    flagged, total = agbook.repair_marks()
    assert (flagged, total) == (1, 2)
    # idempotent: second run flags nothing new
    assert agbook.repair_marks() == (0, 2)
    b = book.report()
    kind = b["kinds"]["ag:bonded"]
    assert kind["n"] == 2 and kind["suspect"] == 1
    assert kind["med_x60"] == 1.6              # suspect excluded from stats
    assert kind["win1.5_x60"] == 1.0
