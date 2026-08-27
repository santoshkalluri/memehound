import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tarfile


ROOT = Path(__file__).resolve().parents[1]


def _project(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "data").mkdir()
    shutil.copy2(ROOT / "backup.sh", project / "backup.sh")
    home = tmp_path / "home"
    home.mkdir()
    return project, home


def _db(path, value):
    with sqlite3.connect(path) as con:
        con.execute("CREATE TABLE evidence(value TEXT)")
        con.execute("INSERT INTO evidence VALUES(?)", (value,))


def _run(project, home):
    return subprocess.run(
        ["bash", str(project / "backup.sh")], cwd=project,
        env={**os.environ, "HOME": str(home)}, text=True,
        capture_output=True)


def test_backup_snapshots_db_and_sqlite_and_excludes_live_triplets(tmp_path):
    project, home = _project(tmp_path)
    _db(project / "data" / "events.db", "db")
    shadow = sqlite3.connect(project / "data" / "shadow.sqlite")
    shadow.execute("PRAGMA journal_mode=WAL")
    shadow.execute("CREATE TABLE evidence(value TEXT)")
    shadow.execute("INSERT INTO evidence VALUES('sqlite')")
    shadow.commit()
    assert (project / "data" / "shadow.sqlite-wal").exists()
    assert (project / "data" / "shadow.sqlite-shm").exists()
    (project / "data" / "note.json").write_text("{}")

    result = _run(project, home)
    shadow.close()

    assert result.returncode == 0, result.stderr
    archive = next((home / "memehound-backups").glob("data-*.tar.gz"))
    with tarfile.open(archive) as tar:
        names = set(tar.getnames())
        assert "db-snapshots/events.db" in names
        assert "db-snapshots/shadow.sqlite" in names
        assert "data/events.db" not in names
        assert "data/shadow.sqlite" not in names
        assert "data/shadow.sqlite-wal" not in names
        assert "data/shadow.sqlite-shm" not in names
        tar.extract("db-snapshots/events.db", tmp_path / "extract",
                    filter="data")
        tar.extract("db-snapshots/shadow.sqlite", tmp_path / "extract",
                    filter="data")
    with sqlite3.connect(tmp_path / "extract/db-snapshots/events.db") as con:
        assert con.execute("SELECT value FROM evidence").fetchone() == ("db",)
    with sqlite3.connect(tmp_path / "extract/db-snapshots/shadow.sqlite") as con:
        assert con.execute("SELECT value FROM evidence").fetchone() == ("sqlite",)


def test_backup_aborts_and_creates_no_archive_when_sqlite_snapshot_fails(tmp_path):
    project, home = _project(tmp_path)
    (project / "data" / "broken.sqlite").write_bytes(b"not sqlite")

    result = _run(project, home)

    assert result.returncode != 0
    assert "sqlite backup failed" in result.stderr
    assert not list((home / "memehound-backups").glob("data-*.tar.gz"))
