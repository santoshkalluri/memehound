#!/usr/bin/env bash
# Fixed-endpoint tweet search — the analyst's only network call.
# Usage: tweetsearch.sh <keyword> [minLikes]     — keyword search
#        tweetsearch.sh @handle  [maxResults]    — that handle's tweets
# HARD monthly budget: 6551 free tier is 3,000 msgs/mo. Governor keeps
# us at <=2500 (headroom for retries); over budget it refuses loudly.
set -euo pipefail
[ -n "${TWITTER_TOKEN:-}" ] || { echo "TWITTER_TOKEN not set" >&2; exit 1; }
BUDGET="${TWEET_BUDGET:-2500}"
COUNTF="$(dirname "$0")/../data/.tweetsearch_count"
MONTH="$(date +%Y-%m)"
read -r M N < "$COUNTF" 2>/dev/null || { M="$MONTH"; N=0; }
[ "$M" = "$MONTH" ] || N=0
if [ "$N" -ge "$BUDGET" ]; then
  echo "tweet budget spent ($N/$BUDGET this month) — refusing" >&2; exit 2
fi
echo "$MONTH $((N + 1))" > "$COUNTF"
Q="${1:?keyword or @handle required}"
jsonq() { printf '%s' "$1" | python3 -c 'import json,sys;print(json.dumps(sys.stdin.read()))'; }
if [[ "$Q" == @* ]]; then
  R="${2:-20}"
  curl -s --max-time 20 -X POST "https://ai.6551.io/open/twitter_user_tweets" \
    -H "Authorization: Bearer $TWITTER_TOKEN" -H "Content-Type: application/json" \
    -d "{\"username\": $(jsonq "${Q#@}"), \"maxResults\": ${R//[^0-9]/}, \"product\": \"Latest\"}"
else
  L="${2:-50}"
  curl -s --max-time 20 -X POST "https://ai.6551.io/open/twitter_search" \
    -H "Authorization: Bearer $TWITTER_TOKEN" -H "Content-Type: application/json" \
    -d "{\"keywords\": $(jsonq "$Q"), \"minLikes\": ${L//[^0-9]/}, \"maxResults\": 20, \"product\": \"Latest\"}"
fi
