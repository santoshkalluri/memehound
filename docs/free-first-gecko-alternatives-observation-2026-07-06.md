# Free-First Gecko Alternatives Observation

Date: 2026-07-06

## Summary

GeckoTerminal should not be replaced by one free API. The free-first path is to
mine our own trade tape and use free/keyed APIs as nomination and verification
layers.

The core idea:

```text
free/cheap nominations
  -> cheap market/safety scoring
  -> only top candidates enter expensive tape mining
  -> local tape + scarce API confirmations decide entries
```

This keeps Memhound useful without burning CoinGecko Demo credits or hammering
Gecko keyless endpoints.

## Current Gecko Jobs

GeckoTerminal currently covers three jobs:

1. New/trending pool discovery.
2. Pair/market data: price, liquidity, volume, m5/h1 stats.
3. Pool trade tape: wallets, buys/sells, USD size, organic/wash, smart-inflow.

The hard and rate-limited job is trade tape.

## Free-First Replacement Stack

### PumpPortal

Use for pump.fun and PumpSwap launch phase.

- `subscribeNewToken`: free launch nomination.
- `subscribeMigration`: free graduation/migration nomination.
- `subscribeTokenTrade` / `subscribeAccountTrade`: metered, not fully free, so
  use only for shortlisted tokens/accounts.

Best role: first-mile launch stream and selected pump/PumpSwap tape.

### DexScreener

Use heavily because it is currently healthy in Memhound.

- Pair address.
- Liquidity.
- Volume.
- Price changes.
- Boosts/profiles/socials.

Best role: free pair/market verification.

Limitation: not a wallet-level trade-tape replacement.

### Solana RPC / Helius / Alchemy

Use to mine our own truth.

- Watch selected wallets.
- Watch selected token/pool accounts.
- Pull/parse transactions for shortlisted tokens.
- Build local buy/sell tape in Memhound storage.

Best role: local tape miner for shortlisted tokens and open positions.

Limitation: more engineering than using Gecko, but it is the right long-term
free/owned path.

### CoinGecko Demo

Use the keyed `/api/v3/onchain/...` route as a scarce priority lane.

- Good for near-entry confirmations.
- Good for open-position diagnostics.
- Good when local tape miner cannot yet decode a token/pool.

Do not route all Gecko traffic through Demo. The monthly 10,000-credit cap is
too small for full-time polling.

### GMGN / Telegram / Cielo

Use as nomination and context sources, not final truth.

- Smart money and KOL signals.
- Channel alerts.
- Wallet/pair ideas.

Every alert still needs Dex/RPC/Jupiter/safety verification before scoring or
trading.

## Proposed Promotion Pipeline

```text
Stage 0: Seen once
  sources: PumpPortal create/migration, Dex boosts/profiles, GMGN/Cielo/Telegram

Stage 1: Cheap market alive
  checks: Dex liquidity, m5/h1 volume, pair age, source overlap

Stage 2: Cheap safety/routing
  checks: RPC mint/freeze/supply, RugCheck/GMGN safety, Jupiter roundtrip

Stage 3: Near-entry tape budget
  checks: local RPC/PumpPortal tape, CoinGecko Demo fallback, Gecko keyless last

Stage 4: Open position
  priority: highest tape/price refresh priority until closed
```

The key rule is: do not fetch trade tape for every token. Tape is only for
tokens that can realistically become entries or are already open positions.

## Budget Rules

Suggested free-first defaults:

- DexScreener: broad market/pair verifier.
- PumpPortal new/migration: always on.
- PumpPortal trade stream: only top shortlisted pump/PumpSwap tokens.
- CoinGecko Demo: around 10 to 12 calls/hour unless manually diagnosing.
- Gecko keyless: fallback only, low rate.
- RPC/Helius/Alchemy: mine tape for top candidates and open positions.

## Implementation Direction

1. Add a local `TapeMiner` service.
2. Feed it only priority mints/pools:
   - open positions;
   - near-green/yellow tokens;
   - smart/KOL nominated tokens;
   - launch tokens crossing velocity/liquidity thresholds.
3. Store normalized tape rows:
   - mint;
   - pair/pool;
   - wallet;
   - side;
   - token amount;
   - SOL/USD size;
   - signature;
   - slot/block time;
   - observed time;
   - source.
4. Let `safety.py` read tape from local storage first.
5. Fall back to CoinGecko Demo only when local tape is missing or stale.
6. Fall back to Gecko keyless only after the keyed budget is exhausted.

## Guardrails

- Do not hammer private/mobile endpoints.
- Do not build account farms.
- Treat app/Telegram/API alerts as nominations, not truth.
- Never let one provider directly trigger a trade without route/safety checks.
- Preserve provider provenance so disagreement can be debugged later.

## Decision

The best free-first route is:

```text
PumpPortal + DexScreener + local RPC tape miner + scarce CoinGecko Demo fallback
```

Gecko becomes optional confirmation instead of a core dependency.

## Sources

- PumpPortal realtime:
  https://pumpportal.fun/data-api/real-time/
- PumpPortal fees:
  https://pumpportal.fun/fees/
- DexScreener API:
  https://docs.dexscreener.com/api/reference
- CoinGecko API:
  https://www.coingecko.com/en/api
- Helius LaserStream:
  https://www.helius.dev/docs/laserstream
- Bitquery Solana DEX trades:
  https://docs.bitquery.io/docs/blockchain/Solana/solana-dextrades/
