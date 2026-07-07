#!/usr/bin/env bash
set -euo pipefail

ROOT="/home/user/f2/memehound"
OUT_DIR="$ROOT/data/oversight"
PROMPT="$ROOT/codex-oversight-prompt.md"
SNAPSHOT="$OUT_DIR/snapshot.json"
STAMP="$(date +%Y-%m-%dT%H%M%S%z)"
OUT="$OUT_DIR/$STAMP.md"
TMP_OUT="$OUT.tmp"
TMP_PROMPT="$OUT_DIR/prompt-$STAMP.md"

mkdir -p "$OUT_DIR"
cd "$ROOT"

.venv/bin/python scripts/codex-oversight-snapshot.py --root "$ROOT" \
  --pretty > "$SNAPSHOT.tmp"
mv "$SNAPSHOT.tmp" "$SNAPSHOT"

{
  cat "$PROMPT"
  printf '\n```json\n'
  cat "$SNAPSHOT"
  printf '\n```\n'
} > "$TMP_PROMPT"

codex exec -C "$ROOT" --sandbox read-only --ephemeral \
  --output-last-message "$TMP_OUT" - < "$TMP_PROMPT" \
  > "$OUT_DIR/codex-exec-$STAMP.log" 2>&1

if [ ! -s "$TMP_OUT" ]; then
  {
    printf '**Status:** Codex oversight failed to produce a report.\n\n'
    printf 'See `%s`.\n' "$OUT_DIR/codex-exec-$STAMP.log"
  } > "$TMP_OUT"
fi

mv "$TMP_OUT" "$OUT"
ln -sfn "$(basename "$OUT")" "$OUT_DIR/latest.md"
rm -f "$TMP_PROMPT"
printf 'codex oversight wrote %s\n' "$OUT"
