# Fast-Lane Latency Options

## Goal

This note records latency ideas for Memhound's future fast lane. The goal is
not to make the whole app high-frequency. The goal is to keep the hot trading
path RAM-first while storage, UI, and research logs run on the side.

Target shape:

```text
stream/API data
  -> RAM buffers / local cache
  -> local filters and math
  -> trade rule
  -> executor
  -> async event-bus storage side path
```

The database must never sit between incoming data and a trade decision.

## Useful Now On Free Infrastructure

### RAM-first decisioning

Incoming market, wallet, and pool data should be evaluated in memory. SQLite,
raw archive, JSONL logs, and UI publishing should stay on the async side path.

### Program-log stream as a "fake gRPC" experiment

Because free tiers usually do not expose a true gRPC firehose, an experiment is
to subscribe to important Solana program logs over WebSocket:

- pump.fun program
- Raydium relevant swap/router programs
- Meteora relevant pool programs

The local process can filter the stream against target wallets or target mints
using hash-set lookups.

Important caveats:

- This is not the same as validator gRPC.
- Program log streams can be huge and may hit provider bandwidth/credit limits.
- Dropped frames, reconnects, and provider policy must be measured before trust.
- Use program-specific subscriptions, not a blind full-chain firehose, unless a
  provider explicitly allows it.

### Local metadata cache

Token metadata should be cached locally after first lookup:

- mint
- symbol/name
- decimals
- supply
- known pair/pool addresses
- provider provenance

Start with an in-process LRU/TTL cache. Add Redis only if multiple processes
need shared low-latency access.

### O(1) wallet and mint lookup

Target wallets, tracked mints, and watched pools should be stored in sets or
dicts, not scanned with linear loops.

```text
incoming wallet -> set/dict lookup -> match/no match
```

### HTTP keep-alive and HTTP/2 where supported

Keep one async HTTP client with connection pooling. Enable HTTP/2 only where the
provider supports it reliably. This reduces TLS/TCP handshake overhead for
Jupiter, DexScreener, Birdeye, RugCheck, and similar HTTP APIs.

### Local DNS cache

Prefer a local DNS cache such as systemd-resolved/unbound over hardcoded IPs.
Hardcoding API IPs can break when providers use CDNs, load balancing, failover,
or certificate/SNI routing.

### Async multi-RPC transaction broadcast

When live trading is armed, the executor can broadcast the same signed
transaction to multiple configured RPC providers concurrently:

```text
signed tx
  -> Helius
  -> QuickNode
  -> Alchemy
  -> Shyft
```

The first successful landing wins; duplicate submissions should be naturally
ignored by Solana as already processed.

Rules:

- Use only configured/authorized RPC endpoints.
- Log per-provider latency and result.
- Do not send through random scraped endpoints.
- Keep blockhash and signature handling deterministic.

### Local AMM simulation

Avoid Jupiter quote calls on the hottest path where possible. Local simulation
should be added gradually:

1. pump.fun bonding-curve math.
2. Raydium constant-product math.
3. Meteora pool math.
4. More complex multi-hop routing later.

Jupiter can remain as fallback, sanity checker, and transaction builder until
local transaction construction is mature.

### Zero-copy / Borsh decoding

For raw account data streams, decode only the byte offsets needed for reserves,
balances, fees, and state flags. Avoid heavy object construction in the hot
path.

### Worker separation

If profiling shows event handling or parsing blocks decisions, split the hot
path into separate workers/processes:

```text
Ear   -> WebSocket/RPC stream capture
Brain -> filters, cache lookups, local math, trade decision
Hand  -> transaction build/broadcast
```

Use bounded queues so storage or UI cannot backpressure the trading path.

### Rust/WASM hot modules

Only add Rust/WASM after profiling proves Python is the bottleneck. Candidate
modules:

- Borsh/account decoding.
- pump.fun curve math.
- Raydium/Meteora math.
- high-volume wallet/mint filter kernels.

## Later Paid/Pro Infrastructure

### Real gRPC streams

Eventually replace or supplement WebSocket feeds with Helius/Triton-style gRPC
streams for account and transaction updates. This should be a faster feed
adapter, not a rewrite of Memhound's scanner/trader model.

### Better execution routing

Later execution work may include:

- Jito bundles/tips.
- Dedicated low-latency RPC.
- Provider-specific send endpoints.
- Better priority-fee policy.
- Prebuilt transaction templates for common pool types.

## Risky Or Not Recommended As Written

### Free proxy/VPN/IP rotation to bypass limits

Do not implement this as a rate-limit bypass. It is fragile, may violate API
terms, and can get accounts or IP ranges blocked. The right fix is batching,
caching, provider quotas, or paid plans.

### Scraping private explorer APIs

Do not rely on undocumented Solscan/SolanaFM/internal browser endpoints as core
infrastructure. If an explorer documents a public API and terms allow it, it can
be considered as a secondary research source.

### Scraped BloXroute/Backpack endpoints

Use only official, documented, allowed endpoints. Do not scrape hidden endpoints
or assume retail-facing infrastructure is free execution infrastructure for
bots.

### GitHub Actions as a 24/7 monitor

Do not use GitHub Actions as always-on production monitoring. It is unreliable
for low-latency work and may violate service expectations. Use it only for
scheduled research jobs or tests.

### Blind full-chain WebSocket firehose

A full-chain log stream on free infrastructure is likely unstable and may create
dropped frames or provider bans. Program-specific streams are the only sensible
experiment.

## External App Price Sources

Apps such as BonkBot and other trading bots may expose near-real-time prices or
trade context through their UI, notifications, or public interfaces. Treat this
as research only until a legitimate data path is identified.

Allowed paths:

- official API
- user-authorized export
- webhook/notification the user controls
- documented public endpoint with acceptable terms

Avoid:

- scraping private app endpoints
- reverse engineering auth-protected flows
- violating app/provider terms

### BonkBot / Telegram Research

BonkBot is interesting because it already aggregates token intelligence and
Telegram-native alerts. Official BonkBot material describes:

- Telegram-based Solana trading.
- Token intelligence and real-time alpha alerts.
- Jupiter-powered routing plus proprietary routing logic.
- A BONKbot Token Alerts Telegram channel.

The Token Alerts docs describe alert sections that are directly relevant to
Memhound research:

- New Pools: new tokens with liquidity pool over 500 USD.
- Renounced: tokens whose mint authority has been renounced.
- Burned: tokens where the liquidity pool has been burned.
- Burned & Renounced.
- 30M Trending: top positive movers over the past 30 minutes.
- Fresh Wallets: recently generated wallets funded and then used to buy a
  token.

This could save Memhound work if it can be consumed cleanly, because BonkBot may
already be doing part of the early filtering we currently perform across
DexScreener, GeckoTerminal, GMGN, and on-chain checks.

Important Telegram limitation:

- A normal Telegram bot cannot read messages from another bot.
- Telegram's Bot API documentation says bots with privacy disabled still receive
  all messages except messages sent by other bots.

Therefore, Memhound cannot simply create its own Telegram bot and read private
messages from `@bonkbot_bot`.

Possible legitimate ingestion paths:

1. Official BonkBot/Telemetry API or webhook, if one exists.
2. User-authorized export or webhook controlled by the user.
3. Public alert-channel ingestion, if Telegram access and terms allow it.
4. Manual/sample capture for research only.
5. Read-only Telegram user-client ingestion through MTProto libraries such as
   Telethon or GramJS, using the user's own Telegram account and only for chats
   or channels the user is allowed to access.

Risky paths to avoid:

- Scraping private Telegram bot chats.
- Reverse engineering BonkBot private endpoints.
- Using another service's auth/session in a way its terms do not allow.
- Auto-trading directly from Telegram alerts without on-chain/provider
  verification.

Recommended Memhound architecture if a legitimate path is found:

```text
BonkBot alert/API message
  -> telegram/bonkbot adapter
  -> raw event-bus archive
  -> parser extracts mint/source/alert type
  -> token nomination
  -> Dex/Gecko/GMGN/RPC/Jupiter verification
  -> radar/trader rules
```

BonkBot should be treated as a nomination source, not ground truth. It can say
"look here"; Memhound still needs to verify liquidity, price, holder/risk state,
sellability, and smart-money evidence before trading.

#### Telethon / Userbot Option

A Telegram "userbot" is a local script that logs in as a normal Telegram user
through Telegram's MTProto API rather than the restricted Bot API.

Why this is technically useful:

- A normal Telegram bot cannot see messages from other bots.
- A user-client can read messages visible to the logged-in Telegram account.
- Telethon/GramJS can subscribe to new message events and push parsed alerts
  into Memhound in near-real time.

Possible flow:

```text
Telegram account receives BonkBot alert/channel message
  -> local Telethon/GramJS user-client event
  -> raw message archived through event bus
  -> parser extracts mint, alert type, liquidity/mcap if present
  -> Memhound token nomination
  -> normal Memhound verification/radar/trader rules
```

Rules for this path:

- Use a dedicated Telegram account if possible, not the main personal account.
- Keep the session file, `api_id`, and `api_hash` secret; a stolen session is
  effectively a logged-in Telegram client.
- Use it read-only: do not send messages, click buttons, or execute trades
  through BonkBot from this integration.
- Treat latency claims as unproven until measured locally; Telegram does not
  provide a hard millisecond SLA for user-client updates.
- Expect message format changes and build the parser defensively.
- Never trade directly from a parsed Telegram alert without Memhound's own
  Dex/Gecko/GMGN/RPC/Jupiter verification.

This is a reasonable experiment for alert ingestion. It is not a replacement
for on-chain/provider verification.

## Practical Priority

Suggested order:

1. Keep hot path explicitly RAM-first and audit any blocking storage calls.
2. Complete side-channel storage for GMGN raw output and WebSocket frames.
3. Add local token metadata cache.
4. Add provider-consensus snapshots.
5. Experiment with program-specific WebSocket firehose filtering.
6. Add pump.fun local curve simulation.
7. Add multi-RPC transaction broadcast for live mode.
8. Add Raydium/Meteora local simulation.
9. Add gRPC as a faster feed when paid infra is available.
10. Research BonkBot/Telegram alert ingestion as an optional nomination source.
11. Prototype read-only Telethon/GramJS ingestion for BonkBot alert messages if
    Telegram and BonkBot access terms allow it.
