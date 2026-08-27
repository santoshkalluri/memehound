import json
import asyncio
import os
import sqlite3
import time

import pytest

from memehound import config
from memehound import sources as S
from memehound.app import App, _close_app_stores
from memehound.jupiter_priority import FREE_DUST_A
from memehound.models import Token
from memehound.shadow_outcomes import (
    DEAD, LIVE_MAX_LATE_S, PENDING, UNKNOWN, outcome_status,
)
from memehound.shadow_store import (
    ACTIVE_EVIDENCE_ERA, ShadowEvidenceStore, unique_export_row,
)
from memehound.trader import SHADOW_MAX, Shadow


def tok(mint: str, price: float = 1.0) -> Token:
    return Token(mint=mint, symbol=mint, price_usd=price)


def durable_shadow(tmp_path, *, persist=True):
    return Shadow(str(tmp_path / "shadow-scored.jsonl"), persist=persist)


def test_jsonl_read_failure_never_commits_migration_done(tmp_path):
    export = tmp_path / "shadow-scored.jsonl"
    export.mkdir()
    db = tmp_path / "shadow-evidence.sqlite"

    with pytest.raises(IsADirectoryError):
        ShadowEvidenceStore(str(db), str(export), writable=True)

    export.rmdir()
    export.write_text(json.dumps({
        "mint": "RECOVERED", "symbol": "R", "kind": "green",
        "t0": 100.0, "p0": 1.0, "p15": 2.0, "p60": 2.0,
        "p240": 2.0, "f": {},
    }) + "\n")
    recovered = ShadowEvidenceStore(str(db), str(export), writable=True)
    assert recovered.con.execute(
        "SELECT count(*) FROM shadow_marks").fetchone()[0] == 1
    assert recovered._migration_done("migration:shadow-jsonl:v1")
    recovered.close()


def test_app_shutdown_closes_audit_even_if_shadow_checkpoint_fails():
    calls = []

    class ShadowStore:
        @staticmethod
        def close():
            calls.append("shadow")
            raise RuntimeError("checkpoint failed")

    class AuditStore:
        @staticmethod
        def close():
            calls.append("audit")

    app = type("App", (), {
        "trader": type("Trader", (), {"shadow": ShadowStore()})(),
        "audit": AuditStore(),
    })()

    with pytest.raises(RuntimeError, match="checkpoint failed"):
        _close_app_stores(app)
    assert calls == ["shadow", "audit"]


def db_rows(shadow, sql, params=()):
    with sqlite3.connect(shadow.db_path) as con:
        return con.execute(sql, params).fetchall()


def test_1001_pending_marks_survive_cache_eviction_and_restart(tmp_path,
                                                               monkeypatch):
    now = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    sh = durable_shadow(tmp_path)
    for i in range(SHADOW_MAX + 1):
        assert sh.mark("green", tok(f"M{i:04d}")) is not None
    assert len(sh.marks) == SHADOW_MAX
    assert len(sh.pending_mints()) == SHADOW_MAX + 1
    sh.close()

    restored = durable_shadow(tmp_path)
    assert len(restored.marks) == SHADOW_MAX
    assert len(restored.pending_mints()) == SHADOW_MAX + 1


def test_failed_sqlite_transaction_is_not_reported_durable(tmp_path):
    sh = durable_shadow(tmp_path)
    with sqlite3.connect(sh.db_path) as con:
        con.execute("""
            CREATE TRIGGER reject_shadow_checkpoint
            BEFORE INSERT ON shadow_checkpoints
            BEGIN SELECT RAISE(ABORT, 'test failure'); END
        """)
    assert sh.mark("green", tok("FAIL")) is None
    assert not any(m.get("mint") == "FAIL" for m in sh.marks)
    assert db_rows(sh, "SELECT count(*) FROM shadow_marks WHERE mint='FAIL'") == [(0,)]


def test_six_hour_dedupe_survives_cache_eviction_and_restart(tmp_path,
                                                             monkeypatch):
    now = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    sh = durable_shadow(tmp_path)
    first = sh.mark("green", tok("DUP"))
    assert first is not None
    for i in range(SHADOW_MAX + 2):
        sh.mark("green", tok(f"OTHER{i}"))
    sh.close()
    restored = durable_shadow(tmp_path)
    assert restored.mark("green", tok("DUP")) is None
    assert db_rows(restored,
                   "SELECT count(*) FROM shadow_marks WHERE mint='DUP' AND kind='green'") == [(1,)]


def test_amend_and_rebase_survive_restart(tmp_path, monkeypatch):
    now = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    sh = durable_shadow(tmp_path)
    mark = sh.mark("convergence", tok("A", 2.0))
    assert sh.amend(mark, {"hold_share": 42.5})
    assert sh.rebase_entry_mark("A", 3.0) == 1
    mark_id = mark["mark_id"]
    sh.close()

    restored = durable_shadow(tmp_path)
    row = restored.get_mark(mark_id)
    assert row["p0"] == 3.0
    assert row["f"]["hold_share"] == 42.5
    assert row["f"]["p0_feed"] == 2.0
    assert row["f"]["p0_src"] == "jup"


def test_future_checkpoints_produce_zero_claims(tmp_path, monkeypatch):
    now = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    sh = durable_shadow(tmp_path)
    sh.mark("green", tok("FUTURE"))
    assert sh.claim_due(now=now) is None


def test_global_claim_is_one_50_mint_batch_per_minute(tmp_path, monkeypatch):
    now = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: now - 901)
    sh = durable_shadow(tmp_path)
    for i in range(120):
        sh.mark("green", tok(f"DUE{i:03d}"))

    first = sh.claim_due(now=now)
    assert first is not None and len(first.mints) == 50
    assert sh.claim_due(now=now, lane="free-dust-b") is None
    assert sh.fill_claim(first.claim_id,
                         {mint: 2.0 for mint in first.mints},
                         attempted_mints=set(first.mints),
                         source="jupiter:test", observed_at=now) == 50
    second = sh.claim_due(now=now + 59.9)
    assert second is None
    second = sh.claim_due(now=now + 60.0)
    assert second is not None and len(second.mints) == 50
    assert not set(first.mints) & set(second.mints)


def test_claim_lease_retries_after_crashed_request(tmp_path, monkeypatch):
    now = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: now - 901)
    sh = durable_shadow(tmp_path)
    sh.mark("green", tok("LEASE"))
    first = sh.claim_due(now=now)
    assert first and first.mints == ("LEASE",)
    assert sh.claim_due(now=now + 59.0) is None
    retry = sh.claim_due(now=now + 60.0)
    assert retry and retry.mints == ("LEASE",)
    assert retry.claim_id != first.claim_id


def test_claim_fill_cannot_alter_omitted_batch(tmp_path, monkeypatch):
    now = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: now - 901)
    sh = durable_shadow(tmp_path)
    sh.mark("green", tok("A"))
    sh.mark("green", tok("B"))
    claim = sh.claim_due(now=now, limit=1)
    assert claim and claim.mints == ("A",)
    assert sh.fill_claim(claim.claim_id, {"A": 2.0}, source="jupiter:test",
                         observed_at=now) == 1
    assert outcome_status(sh.get_latest("A", "green"), "p15") == "priced"
    assert outcome_status(sh.get_latest("B", "green"), "p15") == PENDING


def test_attempted_missing_retries_inside_tolerance(tmp_path, monkeypatch):
    base = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: base)
    sh = durable_shadow(tmp_path)
    sh.mark("green", tok("MISS"))
    claim = sh.claim_due(now=base + 901)
    assert claim
    assert sh.fill_claim(claim.claim_id, {}, attempted_mints={"MISS"},
                         source="jupiter:test", observed_at=base + 901) == 0
    assert outcome_status(sh.get_latest("MISS", "green"), "p15") == PENDING
    retry = sh.claim_due(now=base + 961)
    assert retry and retry.mints == ("MISS",)


def test_attempted_expiry_is_provider_missing(tmp_path, monkeypatch):
    base = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: base)
    sh = durable_shadow(tmp_path)
    sh.mark("green", tok("MISS"))
    claim = sh.claim_due(now=base + 1081)
    assert claim
    assert sh.fill_claim(claim.claim_id, {}, attempted_mints={"MISS"},
                         source="jupiter:test", observed_at=base + 1081) == 1
    row = sh.get_latest("MISS", "green")
    assert outcome_status(row, "p15") == UNKNOWN
    assert row["outcomes"]["p15"]["reason"] == "provider-missing"


def test_unattempted_expiry_is_scheduler_backlog(tmp_path, monkeypatch):
    base = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: base)
    sh = durable_shadow(tmp_path)
    sh.mark("green", tok("BACKLOG"))
    assert sh.expire_unattempted(now=base + 1081) == 1
    row = sh.get_latest("BACKLOG", "green")
    assert outcome_status(row, "p15") == UNKNOWN
    assert row["outcomes"]["p15"]["reason"] == "scheduler-backlog"


def test_only_verified_route_claim_can_write_dead(tmp_path, monkeypatch):
    base = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: base)
    sh = durable_shadow(tmp_path)
    sh.mark("green", tok("DEAD"))
    claim = sh.claim_due(now=base + 901)
    with pytest.raises(ValueError):
        sh.fill_claim(claim.claim_id, {}, dead_mints={"DEAD"},
                      source="jupiter:test", observed_at=base + 901)
    assert outcome_status(sh.get_latest("DEAD", "green"), "p15") == PENDING

    assert sh.fill_claim(claim.claim_id, {}, dead_mints={"DEAD"},
                         source="jupiter-route", observed_at=base + 901) == 1
    assert outcome_status(sh.get_latest("DEAD", "green"), "p15") == DEAD


def test_ram_eviction_does_not_change_durable_rates_or_stats(tmp_path,
                                                              monkeypatch):
    base = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: base)
    sh = durable_shadow(tmp_path)
    for i in range(30):
        m = sh.mark("fresh-green", tok(f"RATE{i}", 1.0))
        sh.force_outcome(m, "p60", price=2.0 if i < 9 else 0.5,
                         observed_at=base + 3600)
    before = sh.recent_hit_rate(kinds=("fresh-green",), lookback=30)
    stats = sh.stats()
    sh.marks.clear()
    assert sh.recent_hit_rate(kinds=("fresh-green",), lookback=30) == before
    assert sh.stats() == stats


def test_active_evidence_era_excludes_legacy_rows(tmp_path, monkeypatch):
    path = tmp_path / "shadow-scored.jsonl"
    path.write_text(json.dumps({"mint": "OLD", "symbol": "OLD",
                                "kind": "green", "t0": 100.0, "p0": 1.0,
                                "p15": 2.0, "p60": 2.0, "p240": 2.0,
                                "f": {}}) + "\n")
    now = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    sh = Shadow(str(path))
    fresh = sh.mark("green", tok("NEW"))
    sh.force_outcome(fresh, "p60", price=0.5, observed_at=now + 3600)
    assert sh.recent_hit_rate(kinds=("green",), lookback=30) == (0.0, 1)


def test_legacy_dedupe_does_not_block_first_active_era_mark(tmp_path,
                                                            monkeypatch):
    now = 2_000_000_000.0
    row = {"mint": "SAME", "symbol": "SAME", "kind": "green",
           "t0": now, "p0": 1.0, "p15": None, "p60": None,
           "p240": None, "f": {}}
    path = tmp_path / "shadow-scored.jsonl"
    path.write_text(json.dumps(row) + "\n")
    monkeypatch.setattr(time, "time", lambda: now)
    sh = Shadow(str(path))
    # This is deliberately the exact same fingerprint as the imported row.
    # Era scoping must hold at the INSERT constraint, not only in the
    # preceding duplicate query.
    active = sh.mark("green", tok("SAME"), observed_at=now)
    assert active is not None and active["evidence_era"] == 2
    assert sh.mark("green", tok("SAME")) is None


def test_jsonl_and_state_migration_is_idempotent_and_deduped(tmp_path):
    row = {"mint": "SAME", "symbol": "S", "kind": "green", "t0": 100.0,
           "p0": 1.0, "p15": 2.0, "p60": 2.0, "p240": 2.0, "f": {}}
    path = tmp_path / "shadow-scored.jsonl"
    path.write_text(json.dumps(row) + "\n")
    sh = Shadow(str(path))
    assert sh.migrate_state([row]) == 0
    assert db_rows(sh, "SELECT count(*) FROM shadow_marks") == [(1,)]
    sh.close()
    restored = Shadow(str(path))
    assert restored.migrate_state([row, row]) == 0
    assert db_rows(restored, "SELECT count(*) FROM shadow_marks") == [(1,)]


def test_db_rebuild_preserves_exported_active_evidence_era(tmp_path,
                                                            monkeypatch):
    now = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    sh = durable_shadow(tmp_path)
    mark = sh.mark("green", tok("ACTIVE-EXPORT"), observed_at=now)
    mark_id = mark["mark_id"]
    for key in ("p15", "p60", "p240"):
        sh.force_outcome(mark, key, price=2.0,
                         observed_at=now + 20_000)
    assert sh.flush_exports() == 1
    sh.close()
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(str(tmp_path / "shadow-evidence.sqlite") + suffix)
        except FileNotFoundError:
            pass

    rebuilt = durable_shadow(tmp_path)
    restored = rebuilt.get_mark(mark_id)
    assert restored is not None and restored["evidence_era"] == 2
    assert rebuilt.stats()["green"]["n"] == 1


def test_explicit_active_pending_state_recovery_stays_claimable(tmp_path):
    path = tmp_path / "shadow-scored.jsonl"
    sh = Shadow(str(path))
    mark_id = "a" * 32
    row = {"mark_id": mark_id, "evidence_era": 2,
           "mint": "ACTIVE-PENDING", "symbol": "A", "kind": "green",
           "t0": 100.0, "p0": 1.0, "p15": None, "p60": None,
           "p240": None, "f": {}}
    assert sh.migrate_state([row]) == 1
    restored = sh.get_mark(mark_id)
    assert restored is not None and restored["evidence_era"] == 2
    assert "ACTIVE-PENDING" in sh.pending_mints()


def test_idless_row_cannot_claim_active_evidence_era(tmp_path):
    sh = durable_shadow(tmp_path)
    row = {"evidence_era": 2, "mint": "IDLESS", "symbol": "I",
           "kind": "green", "t0": 100.0, "p0": 1.0,
           "p15": None, "p60": None, "p240": None, "f": {}}
    assert sh.migrate_state([row]) == 1
    restored = sh.get_latest("IDLESS", "green")
    assert restored is not None and restored["evidence_era"] == 1
    assert "IDLESS" not in sh.pending_mints()


@pytest.mark.parametrize(("era", "mark_id"), (
    (2.9, "fractional-id"),
    (2.0, "float-id"),
    ("2", "string-era-id"),
    (2, ["not", "stable"]),
    (2, 123),
    (2, ""),
    (2, "   "),
    (2, "self-asserted-active-id"),
))
def test_malformed_recovery_identity_cannot_enter_active_era(tmp_path, era,
                                                              mark_id):
    sh = durable_shadow(tmp_path)
    mint = f"BAD-{repr(era)}-{repr(mark_id)}"
    row = {"evidence_era": era, "mark_id": mark_id, "mint": mint,
           "symbol": "B", "kind": "green", "t0": 100.0, "p0": 1.0,
           "p15": None, "p60": None, "p240": None, "f": {}}
    assert sh.migrate_state([row]) == 1
    restored = sh.get_latest(mint, "green")
    assert restored is not None and restored["evidence_era"] == 1
    assert mint not in sh.pending_mints()


def test_legacy_evicted_pending_never_enters_claim_queue(tmp_path):
    row = {"mint": "EVICTED", "symbol": "E", "kind": "green", "t0": 100.0,
           "p0": 1.0, "p15": None, "p60": None, "p240": None, "f": {},
           "evicted_unscored": 1}
    path = tmp_path / "shadow-scored.jsonl"
    path.write_text(json.dumps(row) + "\n")
    sh = Shadow(str(path))
    assert "EVICTED" not in sh.pending_mints()
    assert sh.claim_due(now=20_000.0) is None
    restored = sh.get_latest("EVICTED", "green")
    assert all(restored["outcomes"][key]["reason"] == "legacy-evicted"
               for key in ("p15", "p60", "p240"))


def test_failed_export_remains_retryable_without_saved_flag(tmp_path,
                                                            monkeypatch):
    sh = durable_shadow(tmp_path)
    m = sh.mark("green", tok("EXPORT"))
    for key in ("p15", "p60", "p240"):
        sh.force_outcome(m, key, price=2.0, observed_at=time.time() + 20_000)
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError()))
    assert sh.flush_exports() == 0
    assert db_rows(sh, "SELECT count(*) FROM export_outbox") == [(1,)]
    assert not m.get("_saved")
    monkeypatch.setattr(os, "fsync", real_fsync)
    assert sh.flush_exports() == 1
    rows = [json.loads(line) for line in
            (tmp_path / "shadow-scored.jsonl").read_text().splitlines()]
    assert len({row["mark_id"] for row in rows if row.get("mark_id")}) == 1


def test_passive_reader_performs_zero_writes(tmp_path):
    path = tmp_path / "shadow-scored.jsonl"
    passive = Shadow(str(path), persist=False)
    assert passive.mark("green", tok("NOPE")) is None
    assert passive.fill({"NOPE": 2.0}) == 0
    assert not (tmp_path / "shadow-evidence.sqlite").exists()

    writer = Shadow(str(path))
    writer.mark("green", tok("READONLY"))
    # Keep the WAL writer open: passive mode must not join SQLite's WAL
    # coordination or touch its shared-memory lock file at all.
    assert (tmp_path / "shadow-evidence.sqlite-wal").exists()
    before = (tmp_path / "shadow-evidence.sqlite").stat().st_mtime_ns
    files_before = {path.name: (path.stat().st_size, path.stat().st_mtime_ns)
                    for path in tmp_path.glob("shadow-evidence.sqlite*")}
    passive = Shadow(str(path), persist=False)
    assert passive.store is None
    assert passive.pending_mints() == set()
    assert passive.mark("green", tok("NOPE")) is None
    assert passive.fill({"READONLY": 2.0}) == 0
    passive.close()
    assert (tmp_path / "shadow-evidence.sqlite").stat().st_mtime_ns == before
    assert {path.name: (path.stat().st_size, path.stat().st_mtime_ns)
            for path in tmp_path.glob("shadow-evidence.sqlite*")} == files_before
    writer.close()


def test_readonly_store_api_reads_wal_without_mutating_sqlite(tmp_path):
    path = tmp_path / "shadow-scored.jsonl"
    writer = Shadow(str(path))
    writer.mark("green", tok("WAL"))
    files_before = {p.name: (p.stat().st_size, p.stat().st_mtime_ns)
                    for p in tmp_path.glob("shadow-evidence.sqlite*")}
    readonly = ShadowEvidenceStore(
        str(tmp_path / "shadow-evidence.sqlite"), str(path), writable=False)
    assert readonly.con is not None
    assert [m["mint"] for m in readonly.recent_marks(10)] == ["WAL"]
    readonly.close()
    assert {p.name: (p.stat().st_size, p.stat().st_mtime_ns)
            for p in tmp_path.glob("shadow-evidence.sqlite*")} == files_before
    writer.close()


def test_generic_price_and_dust_schedulers_exclude_shadow(tmp_path):
    app = App.__new__(App)
    app.cfg = config.load(str(tmp_path / "missing.yaml"))
    app.trader = type("Trader", (), {
        "positions": {}, "micro_bags": {}, "ghost": None,
        "shadow": type("Shadow", (), {
            "pending_mints": lambda _self: {"FUTURE", "DUE"},
        })(),
    })()
    app.prices = {}
    app._pool_last = {}
    app._jupiter_dust_at = {}
    app.audit = type("Audit", (), {"write": lambda *_a, **_kw: None})()
    assert app._price_fill_mints({}, 2_000_000_000.0) == []
    assert app._jupiter_dust_rows(2_000_000_000.0) == []


def test_refresh_shadow_claim_updates_only_claim_id(tmp_path, monkeypatch):
    app = App.__new__(App)
    seen = []
    shadow = type("Shadow", (), {
        "fill_claim": lambda _self, claim_id, prices, **kwargs:
            seen.append((claim_id, prices, kwargs)) or 1,
    })()
    app.trader = type("Trader", (), {"shadow": shadow})()

    async def prices(mints, *, lane, priority="background"):
        assert mints == ["A", "B"]
        assert lane == FREE_DUST_A
        return {"A": 2.0}

    monkeypatch.setattr(S, "jup_fresh_prices", prices)
    claim = type("Claim", (), {
        "claim_id": "claim-1", "mints": ("A", "B"),
    })()
    asyncio.run(app._refresh_shadow_claim(claim, FREE_DUST_A))
    assert seen[0][0] == "claim-1"
    assert seen[0][1] == {"A": 2.0}
    assert seen[0][2]["attempted_mints"] == {"A", "B"}


def test_legacy_export_reader_deduplicates_stable_mark_ids():
    seen = set()
    assert unique_export_row({"mark_id": "m1"}, seen)
    assert not unique_export_row({"mark_id": "m1"}, seen)
    assert unique_export_row({"mint": "legacy-without-id"}, seen)


def test_age_retention_prunes_only_exported_terminal_marks(tmp_path,
                                                           monkeypatch):
    old = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: old)
    sh = durable_shadow(tmp_path)
    terminal = sh.mark("green", tok("TERMINAL"))
    sh.mark("green", tok("PENDING"))
    for key in ("p15", "p60", "p240"):
        sh.force_outcome(terminal, key, price=2.0, observed_at=old + 20_000)
    assert sh.flush_exports() == 1
    assert sh.prune_terminal(now=old + 31 * 86400, retention_s=30 * 86400) == 1
    assert sh.get_latest("TERMINAL", "green") is None
    assert sh.get_latest("PENDING", "green") is not None


def test_recent_evidence_survives_ram_eviction_and_restart(tmp_path,
                                                           monkeypatch):
    now = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    sh = durable_shadow(tmp_path)
    sh.mark("insider-survivor", tok("SURVIVOR"))
    for i in range(SHADOW_MAX + 1):
        sh.mark("green", tok(f"FILL{i:04d}"))
    assert not any(m["mint"] == "SURVIVOR" for m in sh.marks)
    sh.close()
    restored = durable_shadow(tmp_path)
    assert restored.has_recent("SURVIVOR", "insider-survivor",
                               since=now - 6 * 3600)


def test_idle_expiry_cycle_is_one_select_and_zero_transactions(tmp_path,
                                                               monkeypatch):
    now = 2_000_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    sh = durable_shadow(tmp_path)
    sh.mark("green", tok("FUTURE"))
    statements = []
    sh.store.con.set_trace_callback(statements.append)
    assert sh.expire_unattempted(now=now) == 0
    sh.store.con.set_trace_callback(None)
    sql = [statement.strip().upper() for statement in statements]
    assert len(sql) == 1 and sql[0].startswith("SELECT 1")
    assert "C.DUE_AT<" in sql[0]
    assert "C.DUE_AT+" not in sql[0]
    assert not any(statement.startswith(("BEGIN", "COMMIT", "UPDATE",
                                         "INSERT", "DELETE"))
                   for statement in sql)


def test_idle_expiry_uses_due_index_under_1032_future_rows(tmp_path):
    sh = durable_shadow(tmp_path)
    con = sh.store.con
    now = 2_000_000_000.0
    with sh.store.transaction():
        con.executemany("""
            INSERT INTO shadow_marks
                (mark_id,fingerprint,mint,symbol,kind,t0,p0,features,
                 evidence_era)
            VALUES(?,?,?,?,?,?,?,?,?)
        """, [(f"load-{i}", f"era2:load-{i}", f"LOAD-{i}", "", "green",
                now, 1.0, "{}", ACTIVE_EVIDENCE_ERA)
               for i in range(1032)])
        con.executemany("""
            INSERT INTO shadow_checkpoints
                (mark_id,checkpoint,due_at,status)
            VALUES(?,?,?,?)
        """, [(f"load-{i}", "p15", now + 900.0, PENDING)
               for i in range(1032)])

    vm_steps = 0

    def count_step():
        nonlocal vm_steps
        vm_steps += 1
        return 0

    changes_before = con.total_changes
    con.set_progress_handler(count_step, 1)
    try:
        assert sh.expire_unattempted(now=now) == 0
    finally:
        con.set_progress_handler(None, 0)
    assert con.total_changes == changes_before
    assert vm_steps < 100

    plan = con.execute("""
        EXPLAIN QUERY PLAN
        SELECT 1 FROM shadow_checkpoints c
        JOIN shadow_marks m ON m.mark_id=c.mark_id
        WHERE c.status=? AND c.due_at<?
          AND m.evidence_era=? LIMIT 1
    """, (PENDING, now - LIVE_MAX_LATE_S,
            ACTIVE_EVIDENCE_ERA)).fetchall()
    details = " | ".join(str(row[3]) for row in plan)
    assert "shadow_checkpoints_due" in details and "due_at<?" in details


def test_export_does_not_read_existing_jsonl(tmp_path, monkeypatch):
    import builtins

    sh = durable_shadow(tmp_path)
    mark = sh.mark("green", tok("EXPORT-NO-SCAN"))
    for key in ("p15", "p60", "p240"):
        sh.force_outcome(mark, key, price=2.0, observed_at=time.time() + 20_000)
    real_open = builtins.open

    def guarded_open(file, mode="r", *args, **kwargs):
        if os.fspath(file) == sh.persist_path and "r" in mode:
            raise AssertionError("export scanned existing JSONL")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    assert sh.flush_exports() == 1
