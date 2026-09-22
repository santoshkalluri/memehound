"""agbook: first-capture-wins, freebie grading, god-mode split, report."""
import json
import time

import pytest

from memehound import agbook
from memehound.agbook import AgBook, CHECKPOINTS, Tail, classify

MINT = "GB68eELgf864" + "x" * 0 + "1" * 32
MINT = MINT[:44]
MINT2 = MINT[:-1] + "2"          # a second valid, distinct base58 mint


def _iso(epoch: float) -> str:
    import datetime
    return datetime.datetime.fromtimestamp(
        epoch, datetime.timezone.utc).isoformat()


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


def test_tail_clamp_mode_inplace_trim_does_not_replay(tmp_path):
    """on_shrink='clamp' (AgNominator ONLY): a same-inode shrink clamps to the
    new EOF, never replaying from 0.

    Models incident 2026-08-08: a crash leaves NUL padding past the last
    record; a nominator armed at the padded EOF must not re-read history when
    the padding is trimmed back to the last complete record (radar flood)."""
    p = tmp_path / "f.jsonl"
    p.write_text('{"a": 1}\n{"b": 2}\n')
    t = Tail(p, on_shrink="clamp")
    assert [r for r in t.read()] == [{"a": 1}, {"b": 2}]
    last_nl = p.stat().st_size
    ino = t.inode
    with open(p, "ab") as f:           # unclean power loss: NUL padding
        f.write(b"\x00" * 1169)
    t.offset = p.stat().st_size        # armed at the padded EOF (the hazard)
    with open(p, "r+b") as f:          # in-place trim back to last record
        f.truncate(last_nl)
    assert p.stat().st_ino == ino      # same inode: in-place, not rotation
    assert [r for r in t.read()] == []  # clamped to EOF: NO replay
    assert t.offset == last_nl


def test_tail_default_reset_does_not_lose_record_on_shrink_then_append(tmp_path):
    """DEFECT-1 regression. DEFAULT (on_shrink='reset'): a same-inode shrink
    that ALSO delivered a NEW record before the next poll must NOT lose that
    record. A min(offset, size) clamp would land past it and drop it forever;
    reset replays from 0 and catches it (duplication recoverable, loss not).
    Contrast: a clamp-mode tail on the SAME sequence loses the record."""
    p = tmp_path / "f.jsonl"
    p.write_text('{"a": 1}\n{"b": 2}\n')          # 18 bytes
    t = Tail(p)                                    # default = reset
    assert [r for r in t.read()] == [{"a": 1}, {"b": 2}]
    assert t.offset == 18
    ino = t.inode
    # in-place rewrite to a SMALLER file that already contains a NEW record
    with open(p, "r+b") as f:
        f.truncate(0)
        f.write(b'{"c": 3}\n')                     # 9 bytes < old offset 18
    assert p.stat().st_ino == ino                  # same inode: in-place
    got = [r for r in t.read()]
    assert {"c": 3} in got                         # NEW record NOT lost
    assert t.offset == 9

    # prove the clamp path WOULD have lost it (why the default is reset)
    p2 = tmp_path / "g.jsonl"
    p2.write_text('{"a": 1}\n{"b": 2}\n')
    tc = Tail(p2, on_shrink="clamp")
    assert [r for r in tc.read()] == [{"a": 1}, {"b": 2}]
    with open(p2, "r+b") as f:
        f.truncate(0)
        f.write(b'{"c": 3}\n')
    assert [r for r in tc.read()] == []            # clamp SKIPS the new record


def test_tail_default_reset_recovers_after_truncate_regrow_past_offset(tmp_path):
    """DEFECT-4 regression (the exact reviewer reproduction). A file truncated
    then rewritten PAST the old offset before the next poll never trips the
    inode or size<offset checks; only the pre-offset FINGERPRINT catches it.
    DEFAULT (reset) must replay from 0 and lose NOTHING."""
    p = tmp_path / "f.jsonl"
    p.write_bytes(b'{"a":1}\n{"a":2}\n')            # 16 bytes
    t = Tail(p)                                     # default reset
    assert [r for r in t.read()] == [{"a": 1}, {"a": 2}]
    assert t.offset == 16
    ino = t.inode
    with open(p, "r+b") as f:                       # rewrite in place PAST 16
        f.truncate(0)
        f.write(b'{"b":1}\n{"b":2}\n{"b":3}\n')     # 24 bytes > offset 16
    assert p.stat().st_ino == ino                   # same inode: not rotation
    assert p.stat().st_size > 16                     # size did NOT drop
    got = [r for r in t.read()]
    assert got == [{"b": 1}, {"b": 2}, {"b": 3}]    # NOTHING lost


def test_tail_clamp_jumps_to_eof_on_truncate_regrow_past_offset(tmp_path):
    """DEFECT-4, nominator path. On a detected rewrite the clamp consumer jumps
    to EOF (flood-averse) rather than replaying history."""
    p = tmp_path / "f.jsonl"
    p.write_bytes(b'{"a":1}\n{"a":2}\n')
    t = Tail(p, on_shrink="clamp")
    assert [r for r in t.read()] == [{"a": 1}, {"a": 2}]
    with open(p, "r+b") as f:
        f.truncate(0)
        f.write(b'{"b":1}\n{"b":2}\n{"b":3}\n')
    assert [r for r in t.read()] == []              # jumped to EOF, no replay


def test_tail_fingerprint_unchanged_normal_append_no_spurious_reset(tmp_path):
    """A plain append leaves the pre-offset bytes identical, so the fingerprint
    matches and streaming continues from offset — no spurious reset/replay."""
    p = tmp_path / "f.jsonl"
    p.write_bytes(b'{"a":1}\n{"a":2}\n')
    t = Tail(p)
    assert [r for r in t.read()] == [{"a": 1}, {"a": 2}]
    off = t.offset
    with open(p, "ab") as f:                        # ordinary append
        f.write(b'{"a":3}\n')
    assert [r for r in t.read()] == [{"a": 3}]      # only the new record
    assert t.offset == off + len(b'{"a":3}\n')


def test_tail_true_rotation_new_inode_reads_from_zero(tmp_path):
    """A brand-new file at the same path (new inode) is a real rotation:
    read the new file from byte 0."""
    import os as _os
    p = tmp_path / "f.jsonl"
    p.write_text('{"a": 1}\n{"b": 2}\n')
    t = Tail(p)
    assert [r for r in t.read()] == [{"a": 1}, {"b": 2}]
    old_ino = t.inode
    other = tmp_path / "rotated.jsonl"
    other.write_text('{"c": 3}\n')
    _os.replace(other, p)              # atomic rename -> new inode at path
    assert p.stat().st_ino != old_ino
    assert [r for r in t.read()] == [{"c": 3}]


def test_tail_copytruncate_to_zero_reads_from_zero(tmp_path):
    """copytruncate rotation (same inode, size -> 0): a per-scan poller observes
    the empty file, offset goes to 0 (reset default), and the new content is
    read from the start. (Both reset and clamp collapse to 0 for a to-0 shrink,
    so this holds regardless of on_shrink.)"""
    p = tmp_path / "f.jsonl"
    p.write_text('{"a": 1}\n{"b": 2}\n')
    t = Tail(p)
    assert [r for r in t.read()] == [{"a": 1}, {"b": 2}]
    ino = t.inode
    with open(p, "r+b") as f:          # copytruncate: same inode, size -> 0
        f.truncate(0)
    assert [r for r in t.read()] == []  # poll sees empty file -> offset 0
    assert t.offset == 0
    with open(p, "a") as f:
        f.write('{"c": 3}\n')
    assert p.stat().st_ino == ino
    assert [r for r in t.read()] == [{"c": 3}]  # new content read from 0


def test_nominator_inplace_trim_after_crash_no_flood(tmp_path):
    """The actual incident guard: AgNominator armed at a NUL-padded EOF must
    not flood radar with historical mints when the padding is trimmed. Uses
    RECENT timestamps so the age guard cannot mask a clamp failure — if the
    nominator replayed from 0, these would nominate."""
    now = time.time()
    p = tmp_path / "ag.jsonl"
    with open(p, "w") as f:            # a backlog of curated (nominatable) rows
        for i in range(50):
            f.write(json.dumps(
                row(key=f"h{i}", t=now, alert_type="kyc_freshy_buy")) + "\n")
    last_nl = p.stat().st_size
    with open(p, "ab") as f:           # unclean power loss NUL padding
        f.write(b"\x00" * 1169)
    nom = agbook.AgNominator(p)
    assert nom.mints() == []           # arms at the PADDED EOF (post-crash)
    assert nom.tail.offset == p.stat().st_size
    with open(p, "r+b") as f:          # repair: trim NUL tail in place
        f.truncate(last_nl)
    assert nom.mints() == []           # clamp to EOF -> NO historical flood


def test_nominator_age_guard_skips_backfilled_history(tmp_path):
    """DEFECT-3 regression: the reconciler re-appends historical Telegram
    messages after downtime with a fresh capture `t` but an OLD `message_at`.
    AgNominator must NOT nominate those stale calls into radar."""
    now = time.time()
    old_iso = _iso(now - 3 * 24 * 3600)     # 3 days old message
    fresh_iso = _iso(now - 30)              # 30 s old message
    p = tmp_path / "ag.jsonl"
    p.write_text("")                        # arm at empty EOF
    nom = agbook.AgNominator(p)
    assert nom.mints() == []
    with open(p, "a") as f:
        # backfill: fresh capture t, but message fired 3 days ago -> SKIP
        f.write(json.dumps(row(key="old", mint=MINT2, t=now,
                               message_at=old_iso,
                               alert_type="kyc_freshy_buy")) + "\n")
        # genuine live alert: message just fired -> NOMINATE
        f.write(json.dumps(row(key="new", mint=MINT, t=now,
                               message_at=fresh_iso,
                               alert_type="kyc_freshy_buy")) + "\n")
    assert nom.mints() == [MINT]            # only the fresh call, not the 3d one


def test_nominator_age_guard_falls_back_to_capture_t(tmp_path):
    """No message_at -> age falls back to capture t. An old-t backfill row with
    no message_at is still skipped; a fresh-t one is nominated."""
    now = time.time()
    p = tmp_path / "ag.jsonl"
    p.write_text("")
    nom = agbook.AgNominator(p)
    assert nom.mints() == []
    with open(p, "a") as f:
        f.write(json.dumps(row(key="stale", mint=MINT2, t=now - 7200,
                               alert_type="kyc_freshy_buy")) + "\n")  # 2h old
        f.write(json.dumps(row(key="fresh", mint=MINT, t=now,
                               alert_type="kyc_freshy_buy")) + "\n")
    assert nom.mints() == [MINT]


def test_nominator_skips_backlog_then_feeds_fresh(tmp_path):
    now = time.time()                  # fresh calls (age guard requires recent)
    p = tmp_path / "ag.jsonl"
    old = row(key="k0", alert_type="kyc_freshy_buy")
    p.write_text(json.dumps(old) + "\n")
    nom = agbook.AgNominator(p)
    assert nom.mints() == []          # first call arms at file end
    assert nom.mints() == []          # backlog never nominated
    with open(p, "a") as f:
        f.write(json.dumps(
            row(key="k1", t=now, alert_type="kyc_freshy_buy")) + "\n")
        f.write(json.dumps(
            row(key="k2", t=now, alert_type="freshy_sell")) + "\n")
        f.write(json.dumps(
            row(key="k3", t=now, alert_type="new_mints")) + "\n")
    assert nom.mints() == [MINT]      # curated only, deduped
    with open(p, "a") as f:
        f.write(json.dumps(
            row(key="k4", t=now, alert_type="convinced_swap")) + "\n")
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


# ------------------------------- durable read cursor (1B, 2026-09-09)
# A replacement nominator armed at EOF discarded an age-zero alert appended
# between the last poll and the restart. The byte cursor is now checkpointed
# after every poll and resumed when the file is provably the same one.

def test_nominator_restart_replays_unread_fresh_alert(tmp_path):
    now = time.time()
    p = tmp_path / "ag.jsonl"
    p.write_text("")
    first = agbook.AgNominator(p)
    assert first.mints() == []                 # armed at EOF, checkpointed
    with open(p, "a") as f:
        f.write(json.dumps(row(key="live", t=now,
                               alert_type="kyc_freshy_buy")) + "\n")
    again = agbook.AgNominator(p)              # the restart
    assert again.mints() == [MINT]             # the unread alert survives
    assert again.mints() == []                 # once (cooldown), no flood
    assert again.tail.offset == p.stat().st_size


def test_nominator_restart_replay_is_age_bounded_and_rewrite_safe(tmp_path):
    """Downtime that outlives NOMINATE_MAX_AGE_S replays nothing (history is
    not a nomination); a file rewritten under the checkpoint (different
    bytes before the saved offset) arms at EOF exactly as before."""
    now = time.time()
    p = tmp_path / "ag.jsonl"
    p.write_text("")
    agbook.AgNominator(p).mints()
    with open(p, "a") as f:
        f.write(json.dumps(row(key="old", mint=MINT2, t=now - 7200,
                               alert_type="kyc_freshy_buy")) + "\n")
        f.write(json.dumps(row(key="fresh", mint=MINT, t=now,
                               alert_type="kyc_freshy_buy")) + "\n")
    again = agbook.AgNominator(p)
    assert again.mints() == [MINT]             # 2h-old row never replays
    again.ack()                                # the inbox took it (1B)
    p.write_text("".join(json.dumps(row(key=f"rewrite{i}", t=now,
                                        alert_type="kyc_freshy_buy")) + "\n"
                         for i in range(4)))   # bigger AND different
    third = agbook.AgNominator(p)
    assert third.mints() == []                 # fingerprint mismatch -> EOF
    assert third.tail.offset == p.stat().st_size


# --------------------------------------------------------------------------
# audit 2026-09-21 finding 1B: a fingerprint that could NOT be read is not
# a fingerprint that DIFFERS. One transient open() failure (EMFILE, EIO)
# used to be judged a rewrite: the nominator (clamp) jumped to EOF and
# checkpointed the skip — an unread alert gone for good, restarts included —
# and the grader Tail (reset) replayed the whole 6.8 GB file. Real Tail /
# AgNominator; only builtins.open is faulted for chosen opens of ONE poll.

class _OpenFault:
    """Fail the listed (mode, nth) opens of `path` while active."""

    def __init__(self, path, fails):
        self.path, self.fails = str(path), set(fails)
        self.n = {"rb": 0, "r": 0}
        self.fired = []
        self._real = None

    def __enter__(self):
        import builtins
        self._real = real = builtins.open

        def fake(file, mode="r", *a, **k):
            if str(file) == self.path and mode in self.n:
                self.n[mode] += 1
                if (mode, self.n[mode]) in self.fails:
                    self.fired.append((mode, self.n[mode]))
                    raise OSError(24, "Too many open files")
            return real(file, mode, *a, **k)
        builtins.open = fake
        return self

    def __exit__(self, *a):
        import builtins
        builtins.open = self._real


def _cursor_offset(p):
    try:
        return json.loads(open(str(p) + ".cursor.json").read())["offset"]
    except OSError:
        return None


def _armed_nominator(tmp_path):
    """History on disk, a nominator armed at EOF (checkpointed)."""
    now = time.time()
    p = tmp_path / "ag-alerts.jsonl"
    p.write_text(json.dumps(row(key="old", mint=MINT2, t=now - 90000)) + "\n")
    nom = agbook.AgNominator(p)
    assert nom.mints() == [] and nom.tail.offset > 0 and nom.tail._fp
    return now, p, nom


@pytest.mark.parametrize("shape", ["rewrite-check", "rolling-anchor",
                                   "all-opens"])
def test_nominator_transient_read_fault_never_skips_an_unread_alert(
        tmp_path, shape):
    """Three placements of one failed open: the rewrite-check read with an
    alert unread on disk, the rolling-anchor read on an empty poll (the
    alert lands after), and every open of the poll. The alert must be
    nominated on the next healthy poll and the on-disk cursor must never
    move past it."""
    now, p, nom = _armed_nominator(tmp_path)
    armed_at = nom.tail.offset
    if shape == "rolling-anchor":
        with _OpenFault(p, {("rb", 2)}) as fault:
            assert nom.mints() == []          # empty poll, anchor unreadable
        assert fault.fired == [("rb", 2)]
        assert nom.tail._fp, "the old fingerprint must be kept, not b''"
        assert nom.tail.offset == armed_at
        with p.open("a") as fh:
            fh.write(json.dumps(row(key="A", mint=MINT, t=now)) + "\n")
        got = nom.mints()                     # the NEXT poll is healthy
    else:
        with p.open("a") as fh:
            fh.write(json.dumps(row(key="A", mint=MINT, t=now)) + "\n")
        fails = ({("rb", 1)} if shape == "rewrite-check"
                 else {("rb", 1), ("rb", 2), ("r", 1)})
        with _OpenFault(p, fails) as fault:
            assert nom.mints() == []          # the faulted poll: nothing
        assert fault.fired, "the fault must have fired"
        assert nom.tail.offset == armed_at, "offset moved on a failed read"
        assert _cursor_offset(p) == armed_at, "skip checkpointed to disk"
        got = nom.mints()                     # next healthy poll
    assert got == [MINT], f"{shape}: the unread alert was skipped"
    nom.ack()
    assert nom.tail.offset == p.stat().st_size
    assert _cursor_offset(p) == p.stat().st_size


def test_grader_tail_transient_read_fault_does_not_replay_from_zero(tmp_path):
    """The default (reset) consumer hits the same line with the opposite
    poison: one failed fingerprint read reset the offset to 0 and re-read
    the whole file (6.8 GB live). Unknown must keep the offset."""
    now = time.time()
    p = tmp_path / "ag-alerts.jsonl"
    with p.open("w") as fh:
        for i in range(5):
            fh.write(json.dumps(row(key=f"old{i}", t=now - 90000)) + "\n")
    t = Tail(p)
    assert len(list(t.read())) == 5
    consumed = t.offset
    with p.open("a") as fh:
        fh.write(json.dumps(row(key="new", mint=MINT2, t=now)) + "\n")
    with _OpenFault(p, {("rb", 1)}) as fault:
        faulted = list(t.read())
    assert fault.fired == [("rb", 1)]
    assert faulted == [], "a failed read must yield nothing"
    assert t.offset == consumed, "offset reset: the whole file replays"
    healthy = list(t.read())
    assert [r["source_key"] for r in healthy] == ["new"]
    assert t.offset == p.stat().st_size


def test_nominator_arm_retries_when_the_checkpoint_fingerprint_is_unreadable(
        tmp_path):
    """A restart whose first fingerprint read fails must not abandon the
    checkpoint for EOF (that skips the alert the checkpoint was kept
    for); it arms nothing and tries again next scan."""
    now, p, nom = _armed_nominator(tmp_path)
    with p.open("a") as fh:
        fh.write(json.dumps(row(key="A", mint=MINT, t=now)) + "\n")
    again = agbook.AgNominator(p)             # the restart
    with _OpenFault(p, {("rb", 1)}) as fault:
        assert again.mints() == []
    assert fault.fired == [("rb", 1)]
    assert again._armed is False
    assert again.mints() == [MINT]            # next scan: resumed, replayed


# --------------------------------------------------------------------------
# outside review 2026-09-22 (1B): an alert is ACKed — offset advanced past
# it in RAM, cursor checkpointed to disk — only after it has been handed to
# the consumer. Two placements of one failure broke that: (a) a transient
# open() failure on the CHECKPOINT file at arm time read as "no checkpoint"
# and armed at EOF, skipping the alert the checkpoint was kept for; (b) an
# OSError mid-read, after one full line was consumed, propagated out of
# mints(), which threw the delivered alert away and let the next empty poll
# checkpoint past it. Real Tail / AgNominator; only ONE open is faulted.

MINT3 = MINT[:-1] + "3"


class _LineFault:
    """A text file whose iteration delivers one full line, then fails."""

    def __init__(self, f):
        self.f = f

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return self.f.__exit__(*a)

    def seek(self, *a):
        return self.f.seek(*a)

    def __iter__(self):
        yield next(iter(self.f))
        raise OSError(5, "Input/output error")


def test_nominator_checkpoint_open_failure_retries_instead_of_arming_at_eof(
        tmp_path, monkeypatch):
    import builtins
    now, p, nom = _armed_nominator(tmp_path)
    with p.open("a") as fh:
        fh.write(json.dumps(row(key="A", mint=MINT, t=now)) + "\n")
    again = agbook.AgNominator(p)             # restart, A unread on disk
    real, fired = builtins.open, []

    def fake(file, mode="r", *a, **k):
        if str(file) == str(again.state_path) and not fired:
            fired.append(mode)
            raise OSError(24, "Too many open files")
        return real(file, mode, *a, **k)
    monkeypatch.setattr(builtins, "open", fake)
    assert again.mints() == []                # this poll: unknown, not EOF
    assert fired == ["r"]
    assert again._armed is False, "a failed checkpoint read armed at EOF"
    assert again.mints() == [MINT]            # next poll: resumed, owed
    again.ack()
    assert _cursor_offset(p) == p.stat().st_size


def test_nominator_mid_read_failure_returns_the_delivered_alert(
        tmp_path, monkeypatch):
    import builtins
    now, p, nom = _armed_nominator(tmp_path)
    armed_at = nom.tail.offset
    with p.open("a") as fh:
        fh.write(json.dumps(row(key="A", mint=MINT, t=now)) + "\n")
        fh.write(json.dumps(row(key="B", mint=MINT3, t=now)) + "\n")
    real = builtins.open

    def fake(file, mode="r", *a, **k):
        f = real(file, mode, *a, **k)
        return _LineFault(f) if (str(file) == str(p) and mode == "r") else f
    monkeypatch.setattr(builtins, "open", fake)
    got = nom.mints()                         # A consumed, then EIO
    monkeypatch.setattr(builtins, "open", real)
    assert got == [MINT], "the delivered alert was discarded"
    assert _cursor_offset(p) == armed_at, "checkpointed before ack()"
    assert nom.mints() == [MINT3]             # the poll ended at A; B next
    nom.ack()
    assert _cursor_offset(p) == p.stat().st_size


def test_nominator_failed_checkpoint_write_keeps_offset_and_retries(
        tmp_path, monkeypatch):
    now, p, nom = _armed_nominator(tmp_path)
    armed_at = nom.tail.offset
    with p.open("a") as fh:
        fh.write(json.dumps(row(key="A", mint=MINT, t=now)) + "\n")
    assert nom.mints() == [MINT]
    after_a = nom.tail.offset
    real_replace = agbook.os.replace

    def boom(*_a, **_k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(agbook.os, "replace", boom)
    nom.ack()                                 # the checkpoint write fails
    assert nom.tail.offset == after_a, "in-memory offset lost"
    assert _cursor_offset(p) == armed_at      # disk still before A
    with p.open("a") as fh:
        fh.write(json.dumps(row(key="B", mint=MINT3, t=now)) + "\n")
    assert nom.mints() == [MINT3], "A re-nominated or B skipped"
    monkeypatch.setattr(agbook.os, "replace", real_replace)
    nom.ack()                                 # retried, now durable
    assert _cursor_offset(p) == p.stat().st_size


def test_grader_tail_mid_read_failure_ends_at_the_last_delivered_line(
        tmp_path, monkeypatch):
    import builtins
    now = time.time()
    p = tmp_path / "ag-alerts.jsonl"
    p.write_text(json.dumps(row(key="old", t=now - 90000)) + "\n")
    t = Tail(p)
    assert len(list(t.read())) == 1
    with p.open("a") as fh:
        fh.write(json.dumps(row(key="new1", mint=MINT2, t=now)) + "\n")
        fh.write(json.dumps(row(key="new2", mint=MINT3, t=now)) + "\n")
    real = builtins.open

    def fake(file, mode="r", *a, **k):
        f = real(file, mode, *a, **k)
        return _LineFault(f) if (str(file) == str(p) and mode == "r") else f
    monkeypatch.setattr(builtins, "open", fake)
    got = [r["source_key"] for r in t.read()]  # must not raise
    monkeypatch.setattr(builtins, "open", real)
    assert got == ["new1"]
    assert [r["source_key"] for r in t.read()] == ["new2"]
    assert t.offset == p.stat().st_size
