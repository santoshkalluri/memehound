# Solscan API Rate Limits - 2026-07-04

## Current Official Limits

Solscan Pro API docs list these public Pro API levels:

| Plan | CU/month | Requests/60 seconds | Price/month |
|---|---:|---:|---:|
| Level 2 | 150,000,000 | 1,000 | $199 |
| Level 3 | 500,000,000 | 2,000 | $399 |
| Level 4 | 1,500,000,000 | 3,000 | $1,099 |
| Enterprise | Contact Solscan | Contact Solscan | Contact Solscan |

The FAQ also mentions a Lite plan:

| Plan | CU/month | Requests/60 seconds | Notes |
|---|---:|---:|---|
| Lite | 20,000,000 | 1,000 | Excludes some multi/bulk endpoints. |

Solscan says all Pro API V2 endpoint CU values are set to 100 CU unless
otherwise documented.

## Endpoint-Specific Limits

Important endpoint constraints found in the docs:

| Endpoint | Limit |
|---|---|
| `transaction/detail/multi` | Maximum 50 transaction signatures per request. |
| `account/transfer/export` | Maximum 5,000 items per request; 10 requests/minute. |
| `account/reward/export` | Maximum 5,000 items per request; 10 requests/minute. |
| `token/holders` legacy v1 route | Maximum 50 records per request. |

Most regular endpoints can still return `429 Too Many Requests` when plan rate
limits are exceeded.

## Memhound Position

Solscan should not be a live trade trigger for Memhound. It is an indexed
explorer API, useful for backfill, parsed transaction verification, holder
checks, export jobs, and post-trade/postmortem analysis.

Use it as:

```text
RPC/Telegram/GMGN/PumpPortal live signal
  -> Memhound decision path
  -> Solscan verification/backfill/archive side path
```

Do not use it as:

```text
Solscan polling -> direct buy
```

Reason: even high paid tiers are request-window and CU limited, some export
routes are capped at 10 requests/minute, and Solscan is HTTP/indexed data rather
than a WebSocket/gRPC execution-speed feed.

## Sources

- Solscan Pro API endpoints/rate table:
  https://docs.solscan.io/solscan-api/pro-api-endpoints.md
- Solscan Pro API FAQ:
  https://pro-api.solscan.io/pro-api-docs/v2.0/faq.md
- Account transfer export endpoint:
  https://pro-api.solscan.io/pro-api-docs/v2.0/reference/v2-account-transfer-export.md
- Transaction detail multi endpoint:
  https://pro-api.solscan.io/pro-api-docs/v2.0/reference/v2-transaction-detail-multi.md
- Solscan API plans page:
  https://solscan.io/apis
