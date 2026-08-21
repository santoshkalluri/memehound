#!/usr/bin/env bash
# Daily snapshot of the evidence (ledger, shadow marks, graded DB, lineage
# book). Code lives in git; this data exists nowhere else.
#
# SQLite files are snapshotted with the sqlite3 backup API (consistent copy
# even while writers commit) into a staging dir; everything else is tarred from
# data/ directly, excluding bulk/derived trees (raw/, db-archive/) and the
# live -wal/-shm files whose state is captured by the .backup copies.
# Rotation must run even when tar warns ("file changed as we read it"),
# so tar's exit status is tolerated explicitly rather than trusted to set -e.
set -uo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)/data"
DST="$HOME/memehound-backups"
STAMP="$(date +%Y%m%d-%H%M)"
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/memehound-backup.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$DST"

mkdir -p "$STAGE/db-snapshots"
PY="$(dirname "$SRC")/.venv/bin/python"
[ -x "$PY" ] || PY=python3
for db in "$SRC"/*.db "$SRC"/*.sqlite; do
    [ -e "$db" ] || continue
    if ! "$PY" - "$db" "$STAGE/db-snapshots/$(basename "$db")" <<'PYEOF'
import sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as s, sqlite3.connect(dst) as d:
    s.backup(d)
PYEOF
    then
        echo "backup.sh: sqlite backup failed for $db" >&2
        exit 1
    fi
done

tar -czf "$DST/data-$STAMP.tar.gz" \
    --exclude='data/raw' \
    --exclude='data/memehound-db-archive' \
    --exclude='data/*.db' \
    --exclude='data/*.db-wal' \
    --exclude='data/*.db-shm' \
    --exclude='data/*.sqlite' \
    --exclude='data/*.sqlite-wal' \
    --exclude='data/*.sqlite-shm' \
    --exclude='data/*.pre-wynn*' \
    --exclude='data/*.bak-*' \
    --warning=no-file-changed \
    -C "$(dirname "$SRC")" data \
    -C "$STAGE" db-snapshots
status=$?
# tar exit 1 = "some files differed" (live JSONL appends) — snapshot is still
# usable; exit >1 = real error: drop the partial tarball so rotation never
# prunes good history in favour of a bad copy.
if [ "$status" -gt 1 ]; then
    echo "backup.sh: tar failed (exit $status), removing partial tarball" >&2
    rm -f "$DST/data-$STAMP.tar.gz"
    exit "$status"
fi

ls -t "$DST"/data-*.tar.gz | tail -n +8 | xargs -r rm --   # keep last 7
