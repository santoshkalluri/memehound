import sqlite3
import subprocess
import sys
import os
from pathlib import Path

from memehound.db_ro import (
    discover_databases,
    execute_read_query,
    inspect_schema,
    is_readonly_sql,
    main,
)


def _db(path):
    con = sqlite3.connect(path)
    con.execute("create table events(id integer primary key, stage text, n integer)")
    con.executemany(
        "insert into events(stage,n) values(?,?)",
        [("wallet", 2), ("wallet", 3), ("scout", 5)],
    )
    con.commit()
    con.close()


def test_discovers_project_db_files_and_skips_sqlite_sidecars(tmp_path):
    root = tmp_path / "repo"
    (root / "data" / "nested").mkdir(parents=True)
    _db(root / "data" / "memehound.db")
    _db(root / "data" / "nested" / "wallet-events.db")
    (root / "data" / "memehound.db-wal").write_text("sidecar", encoding="utf-8")
    (root / "config.yaml").write_text("secret: nope", encoding="utf-8")

    found = discover_databases(root)

    assert found == [
        root / "data" / "memehound.db",
        root / "data" / "nested" / "wallet-events.db",
    ]


def test_inspect_schema_returns_tables_columns_and_counts(tmp_path):
    path = tmp_path / "sample.db"
    _db(path)

    schema = inspect_schema(path)

    assert schema["path"] == str(path)
    assert schema["tables"][0]["name"] == "events"
    assert schema["tables"][0]["row_count"] == 3
    assert [c["name"] for c in schema["tables"][0]["columns"]] == ["id", "stage", "n"]


def test_execute_read_query_opens_readonly_and_returns_rows(tmp_path):
    path = tmp_path / "sample.db"
    _db(path)

    result = execute_read_query(
        path,
        "select stage, sum(n) as total from events group by stage order by stage",
    )

    assert result["columns"] == ["stage", "total"]
    assert result["rows"] == [["scout", 5], ["wallet", 5]]


def test_execute_allows_with_and_safe_schema_pragmas(tmp_path):
    path = tmp_path / "sample.db"
    _db(path)

    with_result = execute_read_query(path, "with x as (select 1 as n) select n from x")
    pragma_result = execute_read_query(path, "pragma table_info(events)")

    assert with_result["rows"] == [[1]]
    assert [r[1] for r in pragma_result["rows"]] == ["id", "stage", "n"]


def test_sql_guard_rejects_writes_attachments_and_multistatements():
    for sql in (
        "update events set n = 0",
        "delete from events",
        "insert into events(stage,n) values('x', 1)",
        "drop table events",
        "attach database 'x.db' as x",
        "select 1; select 2",
        "pragma journal_mode=wal",
    ):
        ok, reason = is_readonly_sql(sql)
        assert ok is False, (sql, reason)


def test_execute_query_rejects_write_even_if_database_is_writable(tmp_path):
    path = tmp_path / "sample.db"
    _db(path)

    try:
        execute_read_query(path, "update events set n = 0")
    except ValueError as exc:
        assert "refusing" in str(exc).lower()
    else:
        raise AssertionError("write query was not rejected")

    con = sqlite3.connect(path)
    assert con.execute("select sum(n) from events").fetchone()[0] == 10
    con.close()


def test_cli_query_prints_table_without_writing(tmp_path, capsys):
    path = tmp_path / "sample.db"
    _db(path)

    rc = main(["query", str(path), "select count(*) as c from events"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "c" in out
    assert "3" in out


def test_script_wrapper_runs_from_repo_root(tmp_path):
    path = tmp_path / "sample.db"
    _db(path)
    repo = Path(__file__).resolve().parents[1]

    proc = subprocess.run(
        [
            sys.executable,
            "scripts/db-ro.py",
            "query",
            str(path),
            "select count(*) as c from events",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert proc.returncode == 0, proc.stderr
    assert "c" in proc.stdout
    assert "3" in proc.stdout


def test_script_wrapper_runs_directly_from_shell(tmp_path):
    path = tmp_path / "sample.db"
    _db(path)
    repo = Path(__file__).resolve().parents[1]
    script = repo / "scripts" / "db-ro.py"
    os.chmod(script, 0o755)

    proc = subprocess.run(
        [
            str(script),
            "query",
            str(path),
            "select count(*) as c from events",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert proc.returncode == 0, proc.stderr
    assert "c" in proc.stdout
    assert "3" in proc.stdout
