#!/usr/bin/env bash
# Fixed-endpoint tweet search — the analyst's only network call.
# Usage: tweetsearch.sh <keyword> [minLikes]     — keyword search
#        tweetsearch.sh @handle  [maxResults]    — that handle's tweets
set -euo pipefail
[ -n "${TWITTER_TOKEN:-}" ] || { echo "TWITTER_TOKEN not set" >&2; exit 1; }
Q="${1:?keyword or @handle required}"
jsonq() { printf '%s' "$1" | python3 -c 'import json,sys;print(json.dumps(sys.stdin.read()))'; }
if [[ "$Q" == @* ]]; then
  N="${2:-20}"
  curl -s --max-time 20 -X POST "https://ai.6551.io/open/twitter_user_tweets" \
    -H "Authorization: Bearer $TWITTER_TOKEN" -H "Content-Type: application/json" \
    -d "{\"username\": $(jsonq "${Q#@}"), \"maxResults\": ${N//[^0-9]/}, \"product\": \"Latest\"}"
else
  M="${2:-50}"
  curl -s --max-time 20 -X POST "https://ai.6551.io/open/twitter_search" \
    -H "Authorization: Bearer $TWITTER_TOKEN" -H "Content-Type: application/json" \
    -d "{\"keywords\": $(jsonq "$Q"), \"minLikes\": ${M//[^0-9]/}, \"maxResults\": 20, \"product\": \"Latest\"}"
fi
