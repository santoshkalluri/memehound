import json
import os
import sqlite3
import time

from rich.console import Console

from memehound import eras, lanetuner, pulse, selfaudit
from memehound.config import Section
from memehound.shadow_outcomes import DEAD, PENDING, UNKNOWN
from memehound.shadow_store import ShadowEvidenceStore
from memehound.trader import Shadow, _unique_legacy_raw


MAINTENANCE_BATCH = 500


def _write_ledger(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def test_pricing_eras_are_reported_as_three_distinct_books(tmp_path):
    _write_ledger(tmp_path / "ledger.jsonl", [
        {"kind": "close", "pnl_usd": 100.0},
        {"kind": "close", "pricing_era": 2, "pnl_usd": 20.0},
        {"kind": "close", "pricing_era": 3, "pnl_usd": -3.0},
    ])

    split = eras.realized_split(str(tmp_path))

    assert split == {
        "honest_usd": 17.0, "honest_closes": 2,
        "era2_usd": 20.0, "era2_closes": 1,
        "exact_route_usd": -3.0, "exact_route_closes": 1,
        "pre_usd": 100.0, "pre_closes": 1,
        # fee-bearing vs fee-free is a separate question from the era, and
        # must be answered from the row's own exit quote rather than from
        # `pricing_era == 3`. The era-3 close here paid no fee, which is
        # exactly the case that made the old proxy 86% wrong.
        "fee_usd": 0.0, "fee_closes": 0,
        "fee_free_usd": 117.0, "fee_free_closes": 3,
    }


def test_selfaudit_recompute_does_not_blend_exact_route_into_era2():
    rows = [
        {"kind": "close", "pricing_era": 2, "pnl_usd": 20.0},
        {"kind": "close", "pricing_era": 3, "pnl_usd": -3.0},
    ]

    totals = selfaudit.recompute_pnl(rows, 1_800_000_000.0)

    assert totals["era2_usd"] == 20.0
    assert totals["exact_route_usd"] == -3.0
    assert totals["lifetime_usd"] == 17.0


def test_pulse_labels_era2_and_exact_route_totals_separately(tmp_path):
    _write_ledger(tmp_path / "ledger.jsonl", [
        {"kind": "close", "pricing_era": 2, "pnl_usd": 20.0},
        {"kind": "close", "pricing_era": 3, "pnl_usd": -3.0},
    ])
    (tmp_path / "trader_state.json").write_text(json.dumps({}))
    cfg = Section({"copy": {"paper_daily_sol_budget": 25.0}})
    console = Console(record=True, width=160)

    console.print(pulse._header(str(tmp_path), cfg))
    rendered = console.export_text()

    assert "era2 +20.00$" in rendered
    assert "exact -3.00$" in rendered
    assert "pnl +17.00$" not in rendered


def test_lanetuner_era2_reader_excludes_exact_route_era3(tmp_path):
    _write_ledger(tmp_path / "ledger.jsonl", [
        {"kind": "open", "mint": "ERA2", "pricing_era": 2},
        {"kind": "open", "mint": "EXACT", "pricing_era": 3},
    ])

    rows = list(lanetuner.iter_era2_rows([str(tmp_path / "ledger.jsonl")]))

    assert [row["mint"] for row in rows] == ["ERA2"]


def test_auditor_raw_amount_matches_trader_legacy_contract():
    cases = [
        ("1", 6),
        ("1.000001", 6),
        ("1.0000009", 6),
        (float(2**53), 0),
        ("18446744073709551615", 0),
    ]

    for qty, decimals in cases:
        assert selfaudit._raw_token_amount(qty, decimals) == \
            _unique_legacy_raw(qty, decimals)


def test_raw_amount_contract_explicitly_rounds_down_before_uniqueness_check():
    assert selfaudit._raw_token_amount("1.000001", 6) == 1_000_001
    assert selfaudit._raw_token_amount("1.0000009", 6) == 0


def test_shadow_recent_query_has_covering_order_index_without_data_loss(tmp_path):
    db = tmp_path / "shadow-evidence.sqlite"
    export = tmp_path / "shadow-scored.jsonl"
    writer = ShadowEvidenceStore(str(db), str(export), writable=True)
    for stamp in (100.0, 200.0, 200.0):
        assert writer.insert_mark({
            "mint": f"M{stamp}-{os.urandom(2).hex()}", "symbol": "M",
            "kind": "green", "t0": stamp, "p0": 1.0, "f": {},
        }) is not None
    ids_before = {row[0] for row in writer.con.execute(
        "SELECT mark_id FROM shadow_marks")}
    writer.close()

    reopened = ShadowEvidenceStore(str(db), str(export), writable=True)
    plan = reopened.con.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM shadow_marks "
        "ORDER BY t0 DESC, mark_id DESC LIMIT 1000").fetchall()
    indexes = {row[1] for row in reopened.con.execute(
        "PRAGMA index_list('shadow_marks')")}
    ids_after = {row[0] for row in reopened.con.execute(
        "SELECT mark_id FROM shadow_marks")}

    assert "shadow_marks_recent" in indexes
    assert not any("TEMP B-TREE" in str(row).upper() for row in plan)
    assert ids_after == ids_before
    reopened.close()


def test_shadow_writer_busy_timeout_cannot_stall_trading_for_30_seconds(tmp_path):
    store = ShadowEvidenceStore(
        str(tmp_path / "shadow-evidence.sqlite"),
        str(tmp_path / "shadow-scored.jsonl"), writable=True)

    timeout_ms = store.con.execute("PRAGMA busy_timeout").fetchone()[0]

    assert 0 < timeout_ms <= 1000
    blocker = sqlite3.connect(store.db_path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    started = time.monotonic()
    result = store.insert_mark({
        "mint": "LOCKED", "symbol": "L", "kind": "green",
        "t0": 100.0, "p0": 1.0, "f": {},
    })
    elapsed = time.monotonic() - started
    blocker.execute("ROLLBACK")
    blocker.close()

    assert result is None
    assert elapsed < 1.5
    assert "locked" in store.last_error.lower()
    store.close()


def test_shadow_insert_fault_is_loud_and_queryable(tmp_path, capsys):
    store = ShadowEvidenceStore(
        str(tmp_path / "shadow-evidence.sqlite"),
        str(tmp_path / "shadow-scored.jsonl"), writable=True)
    store.con.execute("""
        CREATE TRIGGER reject_test_mark BEFORE INSERT ON shadow_marks
        BEGIN SELECT RAISE(ABORT, 'forced insert fault'); END
    """)

    result = store.insert_mark({
        "mint": "FAULT", "symbol": "F", "kind": "green",
        "t0": 100.0, "p0": 1.0, "f": {},
    })

    assert result is None
    assert "forced insert fault" in store.last_error
    assert "shadow store insert failed" in capsys.readouterr().err
    store.close()


def test_writable_shadow_close_runs_bounded_truncate_checkpoint(tmp_path):
    store = ShadowEvidenceStore(
        str(tmp_path / "shadow-evidence.sqlite"),
        str(tmp_path / "shadow-scored.jsonl"), writable=True)
    assert store.insert_mark({
        "mint": "CLOSE", "symbol": "C", "kind": "green",
        "t0": 100.0, "p0": 1.0, "f": {},
    }) is not None
    statements = []
    store.con.set_trace_callback(statements.append)

    store.close()

    assert any("PRAGMA wal_checkpoint(TRUNCATE)" in statement
               for statement in statements)
    with sqlite3.connect(store.db_path) as restored:
        assert restored.execute(
            "SELECT count(*) FROM shadow_marks WHERE mint='CLOSE'").fetchone() == (1,)


def test_busy_shutdown_checkpoint_is_loud_and_bounded(tmp_path, capsys):
    store = ShadowEvidenceStore(
        str(tmp_path / "shadow-evidence.sqlite"),
        str(tmp_path / "shadow-scored.jsonl"), writable=True)
    assert store.insert_mark({
        "mint": "FIRST", "symbol": "F", "kind": "green",
        "t0": 100.0, "p0": 1.0, "f": {},
    }) is not None
    reader = sqlite3.connect(store.db_path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM shadow_marks").fetchone()
    assert store.insert_mark({
        "mint": "SECOND", "symbol": "S", "kind": "green",
        "t0": 200.0, "p0": 1.0, "f": {},
    }) is not None

    started = time.monotonic()
    store.close()
    elapsed = time.monotonic() - started
    reader.execute("ROLLBACK")
    reader.close()

    assert elapsed < 1.5
    assert "checkpoint" in store.last_error
    assert "checkpoint failed" in capsys.readouterr().err


def test_legacy_migration_cannot_create_pending_or_unverified_dead_zombies(
        tmp_path):
    export = tmp_path / "shadow-scored.jsonl"
    export.write_text(json.dumps({
        "mint": "LEGACY", "symbol": "L", "kind": "green",
        "t0": 100.0, "p0": 1.0, "p15": None, "p60": 0.0,
        "p240": None, "f": {},
        "outcomes": {
            "p15": {"status": PENDING, "source": "legacy"},
            "p60": {"status": DEAD, "source": "legacy"},
            "p240": {"status": PENDING, "source": "legacy"},
        },
    }) + "\n")

    store = ShadowEvidenceStore(
        str(tmp_path / "shadow-evidence.sqlite"), str(export), writable=True)
    mark = store.get_latest("LEGACY", "green")

    assert {meta["status"] for meta in mark["outcomes"].values()} == {UNKNOWN}
    assert store.pending_mints() == set()
    store.close()


def _bulk_shadow_rows(store, count, *, terminal=False, attempts=0):
    with store.transaction():
        store.con.executemany("""
            INSERT INTO shadow_marks
                (mark_id,fingerprint,mint,symbol,kind,t0,p0,features,
                 evidence_era,terminal_at,exported_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)
        """, [(f"bulk-{terminal}-{attempts}-{i}",
                f"era2:bulk-{terminal}-{attempts}-{i}", f"BULK-{i}", "B",
                "green", 100.0, 1.0, "{}", 2,
                100.0 if terminal else None, 100.0 if terminal else None)
               for i in range(count)])
        if not terminal:
            store.con.executemany("""
                INSERT INTO shadow_checkpoints
                    (mark_id,checkpoint,due_at,status,attempts)
                VALUES(?,?,?,?,?)
            """, [(f"bulk-{terminal}-{attempts}-{i}", "p15", 1000.0,
                    PENDING, attempts) for i in range(count)])


def test_checkpoint_expiry_includes_attempted_rows_and_is_batched(tmp_path):
    store = ShadowEvidenceStore(
        str(tmp_path / "shadow-evidence.sqlite"),
        str(tmp_path / "shadow-scored.jsonl"), writable=True)
    _bulk_shadow_rows(store, MAINTENANCE_BATCH + 3, attempts=1)

    first = store.expire_unattempted(2000.0)
    second = store.expire_unattempted(2000.0)
    reasons = {row[0] for row in store.con.execute(
        "SELECT DISTINCT reason FROM shadow_checkpoints")}

    assert (first, second) == (MAINTENANCE_BATCH, 3)
    assert reasons == {"provider-missing"}
    store.close()


def test_terminal_pruning_is_batched(tmp_path):
    store = ShadowEvidenceStore(
        str(tmp_path / "shadow-evidence.sqlite"),
        str(tmp_path / "shadow-scored.jsonl"), writable=True)
    _bulk_shadow_rows(store, MAINTENANCE_BATCH + 3, terminal=True)

    first = store.prune_terminal(2000.0, 100.0)
    second = store.prune_terminal(2000.0, 100.0)

    assert (first, second) == (MAINTENANCE_BATCH, 3)
    assert store.con.execute("SELECT count(*) FROM shadow_marks").fetchone()[0] == 0
    store.close()


def test_readonly_shadow_store_reads_sqlite_without_importing_export(tmp_path):
    db = tmp_path / "shadow-evidence.sqlite"
    export = tmp_path / "shadow-scored.jsonl"
    writer = ShadowEvidenceStore(str(db), str(export), writable=True)
    assert writer.insert_mark({
        "mint": "SQLITE", "symbol": "S", "kind": "green",
        "t0": 100.0, "p0": 1.0, "f": {},
    }) is not None
    writer.close()
    export.write_text(json.dumps({
        "mint": "EXPORT-ONLY", "symbol": "E", "kind": "green",
        "t0": 200.0, "p0": 1.0,
    }) + "\n")
    before = (db.read_bytes(), db.stat().st_mtime_ns, export.read_bytes())

    reader = ShadowEvidenceStore(str(db), str(export), writable=False)
    marks = reader.recent_marks(20)
    reader.close()

    assert [mark["mint"] for mark in marks] == ["SQLITE"]
    assert (db.read_bytes(), db.stat().st_mtime_ns, export.read_bytes()) == before


def test_pulse_experiments_uses_sqlite_not_stale_trader_state(tmp_path):
    shadow = Shadow(str(tmp_path / "shadow-scored.jsonl"))
    mark = shadow.mark_price("sqlite-signal", "SQLITE", "SQL", 1.0,
                             observed_at=100.0)
    shadow.force_outcome(mark, "p60", price=2.0, observed_at=3700.0)
    shadow.force_outcome(mark, "p240", price=3.0, observed_at=14500.0)
    shadow.close()
    (tmp_path / "trader_state.json").write_text(json.dumps({
        "shadow": [{"kind": "stale-state", "p0": 1.0,
                    "p60": 0.5, "p240": 0.25}],
    }))

    console = Console(record=True, width=120)
    console.print(pulse._experiments(str(tmp_path)))
    rendered = console.export_text()

    assert "sqlite-signal" in rendered
    assert "stale-state" not in rendered
