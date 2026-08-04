#!/usr/bin/env bash
# Drive cielo_sync repeatedly until the diff stops shrinking.
#
# The tool caps itself at 10 commands / 5 removals per run ON PURPOSE. This
# loop runs it again rather than raising the caps, verifies the audit record
# of every run, and STOPS on the first anomaly — an unacknowledged command, an
# unexpected disappearance, or a refusal. It never widens the blast radius.
#
#   usage: scripts/cielo-sync-converge.sh [max_runs] [pause_seconds]
set -euo pipefail
cd "$(dirname "$0")/.."

MAX_RUNS="${1:-4}"
PAUSE="${2:-60}"

for ((i = 1; i <= MAX_RUNS; i++)); do
    echo "=== run $i/$MAX_RUNS ==="
    if ! .venv/bin/python -m memehound.cielo_sync --apply >/dev/null 2>&1; then
        echo "STOP: sync exited non-zero on run $i; see the newest audit record"
        exit 1
    fi
    latest=$(ls -1t data/cielo-sync/run-*.json | head -1)
    if ! .venv/bin/python scripts/cielo-sync-verify.py "$latest"; then
        echo "STOP: verification failed for $latest"
        exit 1
    fi
    if [[ $i -lt $MAX_RUNS ]]; then
        .venv/bin/python -c "import time; time.sleep($PAUSE)"
    fi
done
