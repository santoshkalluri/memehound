#!/usr/bin/env bash
# Daily snapshot of the evidence (ledger, shadow marks, graded DB, lineage
# book). Code lives in git; this data exists nowhere else.
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)/data"
DST="$HOME/memehound-backups"
mkdir -p "$DST"
tar -czf "$DST/data-$(date +%Y%m%d-%H%M).tar.gz" -C "$(dirname "$SRC")" data
ls -t "$DST"/data-*.tar.gz | tail -n +8 | xargs -r rm --   # keep last 7
