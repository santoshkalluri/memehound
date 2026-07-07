# CoinGecko Demo Onchain Observation

Date: 2026-07-06

## Summary

The CoinGecko Demo API plan is useful for Memhound, but it should be treated as
a keyed priority budget, not as an unlimited replacement for all current
GeckoTerminal polling.

Observed dashboard state from the user:

- Plan: Demo
- Monthly credits: 10,000
- Remaining credits: 9,999
- Rate limit: 100 calls/minute
- Replenish date: 2026-08-01

No API key or account email is stored in this note.

## Why It Helps

Memhound currently uses the keyless GeckoTerminal public API:

```text
https://api.geckoterminal.com/api/v2
```

Current implemented calls:

```text
/networks/solana/new_pools?page=1
/networks/solana/trending_pools?page=1
/networks/solana/pools/{pool}/trades
```

Official CoinGecko Demo authentication uses:

```text
https://api.coingecko.com/api/v3
x-cg-demo-api-key: <api-key>
```

For onchain/GeckoTerminal data, the same paths move under `/onchain`:

```text
/onchain/networks/solana/new_pools
/onchain/networks/solana/trending_pools
/onchain/networks/solana/pools/{pool_address}/trades
```

That is materially better than keyless GeckoTerminal because CoinGecko documents
keyless GeckoTerminal around 10 calls/minute and not suitable for production
polling, while the Demo dashboard shows a keyed 100 calls/minute burst limit.

## The Catch

The monthly cap is the real constraint.

Recent local Memhound GeckoTerminal usage:

```text
Last 24h total Gecko calls: 11,801
Last 24h successful Gecko calls: 6,273
Average total rate: ~8.20 calls/minute
Average successful rate: ~4.36 calls/minute
```

CoinGecko Demo deducts one credit per successful HTTP 200 request. At the current
successful Gecko rate, 10,000 credits lasts about 1.6 days. If the keyed route
removes 429s and all current attempted calls succeed, the budget can burn in
less than one day.

Sustainable monthly Demo usage is only:

```text
10,000 credits / 30 days ~= 333 successful calls/day
333 successful calls/day ~= 0.23 successful calls/minute average
```

So the 100 calls/minute number is a burst limit, not the speed Memhound can run
continuously for a full month on Demo.

## Recommended Use In Memhound

Do not route all existing Gecko traffic through the Demo key blindly.

Use the Demo key for:

- Gecko/onchain discovery calls that are cheap and decision-useful.
- Trade tape for open positions.
- Trade tape for near-entry candidates where organic tape, whale buy, or smart
  inflow can change the decision.
- Manual diagnostics and postmortems.

Avoid using the Demo key for:

- Every candidate every scan.
- Low-ranked tokens that cannot become green/yellow.
- Repeated tape refreshes when the last tape result cannot change a decision.
- Backfills that should run through a separate paid/indexed source.

## Implementation Notes

Current code has no CoinGecko keyed onchain integration. It still points
GeckoTerminal calls at `api.geckoterminal.com/api/v2`.

The clean implementation is:

1. Add optional `coingecko_demo_key` configuration or environment variable.
2. Add `api.coingecko.com` to the HTTP host rate limiter separately from
   `api.geckoterminal.com`.
3. When the key exists, call `/api/v3/onchain/...` with header
   `x-cg-demo-api-key`.
4. Keep keyless GeckoTerminal as fallback only.
5. Add a monthly/daily credit budget in Memhound so 10k credits cannot be
   silently exhausted.
6. Prioritize discovery and decision-critical tape before low-value enrichment.

## Decision

Helpful: yes.

Production backbone: not by itself.

Best role: keyed Gecko/onchain fallback and priority enrichment while Memhound
uses PumpPortal, Helius/onchain decoding, DexScreener, GMGN, and eventually
Birdeye for higher-volume realtime work.

## Sources

- CoinGecko Demo authentication:
  https://docs.coingecko.com/demo/reference/authentication
- CoinGecko keyless public API limits:
  https://docs.coingecko.com/docs/keyless-public-api
- CoinGecko API plan/rate-limit overview:
  https://www.coingecko.com/en/api
- CoinGecko onchain pool trades endpoint:
  https://docs.coingecko.com/demo/reference/pool-trades-contract-address
- CoinGecko onchain new pools endpoint:
  https://docs.coingecko.com/demo/reference/latest-pools-network
- CoinGecko onchain trending pools endpoint:
  https://docs.coingecko.com/demo/reference/trending-pools-network
