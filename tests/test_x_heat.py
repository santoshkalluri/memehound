"""x_heat evidence field (record-only, no experiment clock): the mention
window's math must be honest — a wrong count would poison the very
top-marker sample (>=10/hr = 0/12 winners) the stamp exists to grow, and
a fake zero on a dark feed would read as "quiet coin" in the readout."""
import json
import sqlite3
import time

from memehound.kolbook import KolBook
from memehound.x_heat import X_HEAT_MENTIONS_HR, XHeat

MINT_A = "A" * 40                       # valid base58, length in range
MINT_B = "B" * 40
EVM = "0xdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef"


def test_window_counts_only_the_last_hour():
    xh = XHeat()
    now = time.time()
    xh.note(MINT_A, "alpha", now - 3700)    # outside the hour
    xh.note(MINT_A, "beta", now - 1800)
    xh.note(MINT_A, "gamma", now - 60)
    s = xh.snapshot(MINT_A)
    assert s["mentions_1h"] == 2
    assert s["authors_1h"] == 2
    assert s["x_heat"] is False


def test_ca_only_join_rejects_evm_addresses():
    # the study's CATE lesson: the loudest "CATE" was an EVM token sharing
    # the ticker — a non-base58 address must never enter the window
    xh = XHeat()
    now = time.time()
    xh.note(EVM, "alpha", now)
    assert xh.snapshot(EVM) == {}           # nothing absorbed: feed dark
    xh.note(MINT_A, "alpha", now)
    assert xh.snapshot(EVM) == {"mentions_1h": 0, "authors_1h": 0,
                                "x_heat": False}


def test_author_dedupe_splits_mentions_from_voices():
    xh = XHeat()
    now = time.time()
    for i in range(12):                     # 12 tweets, 3 distinct authors
        xh.note(MINT_A, f"spammer{i % 3}", now - i)
    s = xh.snapshot(MINT_A)
    assert s["mentions_1h"] == 12
    assert s["authors_1h"] == 3


def test_threshold_boundary_at_ten_per_hour():
    xh = XHeat()
    now = time.time()
    for i in range(X_HEAT_MENTIONS_HR - 1):
        xh.note(MINT_A, f"h{i}", now - i)
    assert xh.snapshot(MINT_A)["x_heat"] is False
    xh.note(MINT_A, "one-more", now)
    assert xh.snapshot(MINT_A)["x_heat"] is True


def test_dark_feed_stamps_nothing_flowing_feed_stamps_zero():
    xh = XHeat()
    assert xh.snapshot(MINT_A) == {}        # never fed: unknown, no stamp
    xh.note(MINT_B, "alpha", time.time())
    s = xh.snapshot(MINT_A)                 # flowing feed, quiet coin
    assert s == {"mentions_1h": 0, "authors_1h": 0, "x_heat": False}


def test_seed_reads_db_and_dedupes_against_live_notes(tmp_path):
    db = tmp_path / "events.db"
    con = sqlite3.connect(db)
    con.execute("create table events (t real, stage text, mint text, "
                "payload_json text)")
    now = time.time()
    rows = [(now - 300 - i, "gmgn_x", MINT_A,
             json.dumps({"token_address": MINT_A,
                         "screen_name": f"@caller{i}"})) for i in range(4)]
    rows.append((now - 5000, "gmgn_x", MINT_A,          # outside seed window
                 json.dumps({"token_address": MINT_A,
                             "screen_name": "@ancient"})))
    rows.append((now - 60, "radar", MINT_A,             # wrong stage
                 json.dumps({"token_address": MINT_A,
                             "screen_name": "@radarrow"})))
    con.executemany("insert into events values (?,?,?,?)", rows)
    con.commit()
    con.close()
    xh = XHeat()
    xh.seed(str(db))
    s = xh.snapshot(MINT_A)
    assert s["mentions_1h"] == 4            # ancient + wrong-stage excluded
    # kolbook re-delivers a seeded row (cursor overlap): exact duplicate
    # must not double-count, a genuinely new tweet must
    xh.note(MINT_A, "caller0", now - 300)
    assert xh.snapshot(MINT_A)["mentions_1h"] == 4
    xh.note(MINT_A, "caller0", now)
    assert xh.snapshot(MINT_A)["mentions_1h"] == 5


def test_seed_missing_db_leaves_feed_dark(tmp_path):
    xh = XHeat()
    xh.seed(str(tmp_path / "absent.db"))
    assert xh.snapshot(MINT_A) == {}


def test_kolbook_poll_feeds_every_ca_row_even_stale(tmp_path):
    # the hook sits BEFORE the freshness skip: a tweet older than
    # FRESH_CALL_S makes no kol-call mark but still lands in the window
    db = tmp_path / "events.db"
    con = sqlite3.connect(db)
    con.execute("create table events (t real, stage text, mint text, "
                "payload_json text)")
    now = time.time()
    con.execute("insert into events values (?,?,?,?)",
                (now - 1200, "gmgn_x", MINT_A,
                 json.dumps({"token_address": MINT_A,
                             "screen_name": "@stale_caller"})))
    con.commit()
    con.close()
    kb = KolBook(str(db), str(tmp_path))
    kb._cursor_t = now - 3600
    xh = XHeat()
    kb.on_mention = xh.note

    class _Shadow:
        marks = []

        def mark(self, *a, **kw):
            raise AssertionError("stale tweet must not mark")

    kb.poll({}, _Shadow(), now=now)
    s = xh.snapshot(MINT_A)
    assert s["mentions_1h"] == 1
    assert s["authors_1h"] == 1
