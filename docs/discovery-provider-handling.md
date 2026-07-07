# Discovery Provider Handling

## Scope

This note records how Memhound currently handles overlapping discovery data from
DexScreener, GeckoTerminal, GMGN, and pump.fun/PumpPortal, plus the gap that
should be fixed next.

## Current Behavior

Memhound treats these sources as different discovery windows into the same
market:

- DexScreener: token profiles, boosts, pair data, price, liquidity, volume,
  market cap/FDV, socials, websites.
- GeckoTerminal: new pools, trending pools, pool trades/tape.
- GMGN: trending, signals, hot searches, trenches, smart-money/KOL activity,
  token security, pool, holder/trader/kline context.
- pump.fun/PumpPortal: brand-new launch stream and launch-lane token creation.
- Birdeye: scout/wallet nomination, not direct token discovery for trading.

The scanner dedupes discoveries by mint:

```text
found[mint] = set(source names that surfaced the token)
```

So if the same token appears from DexScreener, GeckoTerminal, GMGN, and
pump.fun, Memhound stores one token object and records all source labels in
`Token.sources`.

Source overlap is already used as a signal. More independent sources surfacing
the same mint increases momentum scoring.

## Current Protections

Memhound already has several protections around mixed-provider data:

- `seen_at` / `market_age_s` tracks market-data freshness.
- `radar.max_stale_s` rejects retained tokens whose market data is stale.
- Pair downgrade protection prevents thin parasite pools from overwriting a
  stronger existing pair.
- DexScreener/Gecko pair-market fields are protected from being rewound by GMGN
  deep-enrichment data during the freshness window.
- Audit snapshots include source labels, pair address, dex, seen time, market
  age, market cap, FDV, and GMGN fields for postmortem debugging.

## Known Gap

Memhound does not yet have a full multi-provider consensus layer.

Today, provider fields are merged into one current token object. That is useful
and fast, but it means conflicting provider claims are not fully preserved or
scored as first-class evidence.

The missing behavior is:

```text
DexScreener says price/mcap/liquidity X
GeckoTerminal says price/mcap/liquidity Y
GMGN says price/mcap/liquidity Z

Memhound should preserve each provider claim, compare disagreement, choose the
best trusted value, lower confidence when disagreement is large, and show that
provider disagreement clearly in the UI/audit trail.
```

## Desired Next Improvement

Add a provider-consensus layer before radar scoring:

- Store per-provider market snapshots per mint.
- Compare price, liquidity, market cap/FDV, volume, pair address, and dex.
- Select a canonical market view with explicit source/provenance.
- Penalize or block entries when providers disagree beyond configured bounds.
- Surface disagreement in the UI and audit logs.
- Keep raw provider payloads in the event archive for replay/debugging.

This is not about adding more APIs. It is about making Memhound more responsible
with overlapping data it already receives.

## Next Fix: Complete Side-Channel Storage

Memhound already fans out shared HTTP API responses through the event bus:

```text
API response
  -> Memhound live path
  -> event bus storage path
```

This currently works for the shared HTTP layer, including providers such as
DexScreener, GeckoTerminal, Birdeye, RugCheck, Jupiter, pump.fun frontend, and
Solana RPC HTTP calls.

The next fix is to close the remaining storage gaps:

- GMGN is called through `gmgn-cli`, so raw GMGN CLI output is not automatically
  archived through the shared HTTP event-bus path.
- WebSocket feeds are processed into normalized events, but every raw wallet,
  pool, launch, or tape frame is not archived the same way as HTTP responses.

Desired behavior:

```text
GMGN raw response
  -> Memhound normalized/token path
  -> event bus raw archive path

WebSocket raw frame
  -> Memhound live feed path
  -> event bus raw archive path
```

This keeps Memhound's live path smooth while giving the project complete replay
and postmortem visibility.
