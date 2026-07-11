# memehound data-source research — July 2026

Web-verified against official docs/pricing pages on 2026-07-11. Budget doctrine applied: free first, ~$50/mo unspent, paid needs an evidence gate.

Key context checks against current stack: Helius Developer $49 = 10M credits/mo, 50 RPS, WS incl. Helius extensions, LaserStream gRPC **Devnet only** (mainnet gRPC starts at Business $499) — verified at https://www.helius.dev/docs/billing/plans.

---

## Ranked shortlist (top 5)

### 1. PumpPortal WebSocket — WIRE-NOW
The dormant key is leaving free real-time data on the table. `subscribeNewToken` and `subscribeMigration` are **free, no API key**. `subscribeTokenTrade` / `subscribeAccountTrade` need a key + wallet with ≥0.02 SOL; pump.fun **bonding-curve trades are free**, only PumpSwap (post-migration) trades are metered at **0.01 SOL per 10,000 events** (~$1.50–2/10k). Limits: one WS connection, ≤200 subscribe msgs/s, ≤5,000 addresses per message, HTTP endpoints 25 req/s.
**Adds:** a second independent pump.fun launch/migration feed (redundancy vs Helius WS = fewer missed launches), and `subscribeAccountTrade` is a near-free **wallet-copy feed mirror** — exactly the logsSubscribe-equivalent asked about, pre-parsed into trade events. Fits the ears pattern trivially (one WS, JSON events).
Sources: https://pumpportal.fun/data-api/real-time/ · https://pumpportal.fun/FAQ/ · https://pumpportal.fun/fees/

### 2. SolanaTracker Data API free tier — WIRE-NOW (as slow-path intelligence + grader candidates)
Free: **10,000 req/mo, 3 req/s, €0, no card** (verified https://docs.solanatracker.io/pricing). 70+ REST endpoints including things nothing in the current stack provides:
- `GET /v2/pnl/leaderboard/top` — Solana traders leaderboard → **grader candidates**
- `GET /v2/pnl/wallets/{wallet}` (+ /performance, /risk, /highlights) — wallet PnL & risk → score copy-feed wallets
- `GET /v2/pnl/tokens/{token}/first-buyers` and `/traders` — insider/early-buyer graphs
- `GET /tokens/{token}/holders*` — holder quality
10k/mo ≈ 330/day, so: nightly leaderboard pull + on-demand wallet grading and first-buyer checks at decision time, never in the hot loop. Chain grader keeps final call. Datastream WS requires Premium €397 — ignore.
**Skip its price/chart endpoints** — duplicate DexScreener/Gecko.
Sources: https://docs.solanatracker.io/pricing · https://docs.solanatracker.io/llms.txt · https://www.solanatracker.io/data-api

### 3. Execution prep: Jito tip floor + Helius getPriorityFeeEstimate — WIRE-NOW (dry-run now, needed for live)
- Jito tip floor: `https://bundles.jito.wtf/api/v1/bundles/tip_floor` — free, returns landed-tip percentiles (25/50/75/95/99th + EMA). `sendBundle` default **5 RPS** without auth key; tip must go to one of 8 tip accounts. Docs: https://docs.jito.wtf/lowlatencytxnsend/
- Helius `getPriorityFeeEstimate` is a standard RPC extension on your existing key (1 credit/call per Helius pricing; six levels Min→UnsafeMax, `recommended: true` mode). Already paid for — wire it into the paper-trade fill model now so live fills inherit a calibrated fee policy. Docs: https://www.helius.dev/docs/priority-fee-api
- Jupiter Swap API: free key tier = **1 RPS / 60 RPM** (keyless lite 0.5 RPS); note `/swap/v2/execute` and `/tx/v1/submit` have separate higher buckets. Fine for paper + early live at your trade rate. Docs: https://developers.jup.ag/docs/portal/rate-limits
**Adds:** measured tip/fee inputs = realistic paper fills today, reliable landing later. Zero new spend.

### 4. dRPC free tier as redundant logsSubscribe leg — EXPERIMENT
dRPC free: **210M CU/mo** routed to public/community nodes, and Solana **WebSocket subscriptions (incl. logsSubscribe) are supported and CU-priced** (https://drpc.org/docs/pricing/subscriptions/solana · https://drpc.org/chainlist/solana-mainnet-rpc). That is a genuinely free WS mirror for the wallet-copy feed — the thing Alchemy free can't do. Unproven: public-node latency/slot lag vs Helius. Experiment = run it side-by-side for a week, measure event lag; keep only if it catches events Helius/QuickNode miss or covers outages. (Ankr ~30 RPS free and Chainstack free tier exist as further fallbacks, but dRPC's WS support is the best-documented.)

### 5. Bubblemaps API — EXPERIMENT (bundle/cluster signal we lack)
Official API exposes **clusters, Decentralization Score, wallet labels, holders, transfers** — the closest thing to programmatic bundle/insider-graph detection (RugCheck covers authorities/LP, not wallet clustering). Requires signup for an API key; free-tier limits are NOT published on public pages (blog points to a Plans & Pricing page behind login) — so: sign up, read the actual quota, and only wire if the free quota supports ~50–100 token checks/day. If no usable free tier → PAID-LATER behind an evidence gate (does cluster score beat RugCheck+first-buyers on rug prediction?).
Sources: https://blog.bubblemaps.io/get-started-with-bubblemaps-api/ · https://bubblemaps.io/

---

## Full table

| Candidate | Category | Adds (that we lack) | Verified free-tier limits | Integration effort | Verdict |
|---|---|---|---|---|---|
| **PumpPortal WS** | Realtime | 2nd pump.fun launch/migration feed; near-free account-trade stream (wallet-copy mirror) | newToken/migration free no key; token/account trades: key + 0.02 SOL wallet, bonding-curve free, PumpSwap 0.01 SOL/10k events; 1 conn, ≤200 sub msgs/s, ≤5k addrs/msg ([real-time docs](https://pumpportal.fun/data-api/real-time/), [FAQ](https://pumpportal.fun/FAQ/)) | Low — one WS, JSON events, fits ears | **WIRE-NOW** |
| **SolanaTracker Data API** | Intelligence + wallet intel | Trader leaderboard, wallet PnL/risk, first-buyers, holder endpoints | 10k req/mo, 3 rps, €0 ([pricing](https://docs.solanatracker.io/pricing)); Datastream WS = Premium €397 only | Low — REST, but must budget 330/day | **WIRE-NOW** (slow path; skip its price/chart endpoints — dup of DexScreener/Gecko) |
| **Helius getPriorityFeeEstimate** | Execution | Calibrated priority fees | On existing $49 plan, 1 credit/call ([docs](https://www.helius.dev/docs/priority-fee-api)) | Trivial — same RPC key | **WIRE-NOW** |
| **Jito tip floor / bundles** | Execution | Landed-tip percentiles; atomic bundle submission for live | tip_floor free; sendBundle 5 RPS default ([docs](https://docs.jito.wtf/lowlatencytxnsend/)) | Low (tip floor) / Med (bundles) | **WIRE-NOW** (tip floor); bundles when live |
| **Jupiter Swap API (keyed free)** | Execution | Slightly better than keyless lite | Free key: 1 RPS/60 RPM; keyless 0.5 RPS ([rate limits](https://developers.jup.ag/docs/portal/rate-limits)) | Trivial — already integrated | **WIRE-NOW** (get the free key) |
| **dRPC free** | Realtime redundancy | Free WS logsSubscribe leg (Alchemy free can't) | 210M CU/mo on public nodes; WS subs CU-priced ([subs pricing](https://drpc.org/docs/pricing/subscriptions/solana)) | Low — same logsSubscribe code as QuickNode | **EXPERIMENT** (measure lag) |
| **Bubblemaps API** | Bundle/insider | Cluster detection, decentralization score, wallet labels | Free-tier quota unpublished; key via signup ([blog](https://blog.bubblemaps.io/get-started-with-bubblemaps-api/)) | Med — REST per-token | **EXPERIMENT** → PAID-LATER if no free quota |
| **trench.bot bundle scanner** | Bundle | Pump.fun bundled-supply % , wallets, hold-vs-sold | Free but **no public API** — Telegram bot @TrenchScannerBot only ([docs](https://docs.trench.bot/bundle-tools/bundle-scanner-guide)) | Low-Med — reuse existing Telegram-listener ears to query the bot | **EXPERIMENT** (clever reuse of TG ears) |
| **Bitquery** | Realtime + intelligence | Decoded DEX-trade streams, GraphQL history | Pricing page shows **7-day trial** (1M points, 100k stream-min, 10 conns), Personal $39/mo has **no** streaming; Apr-2026 blog claims "free Solana gRPC per program terms" — terms unpublished ([pricing](https://bitquery.io/pricing), [blog](https://bitquery.io/blog/bitquery-april-2026-release)) | Med — GraphQL/gRPC schemas | **EXPERIMENT** (burn the trial, verify the "free gRPC" claim; else SKIP) |
| **Dune API** | Wallet intel | Curated smart-money/PnL dashboards via SQL | Free plan 2,500 credits/mo ([pricing](https://dune.com/pricing), [credits](https://docs.dune.com/learning/how-tos/credit-system)) | Med — queries are batch, minutes-stale | **EXPERIMENT** (weekly grader-candidate refresh only; useless for realtime) |
| **GMGN OpenAPI / web endpoints** | Wallet intel | Wallet classification (smart money/sniper/bundler/rat), already consumed via Android automation | Official OpenAPI now exists ([github.com/GMGNAI/gmgn-skills](https://github.com/GMGNAI/gmgn-skills)); web endpoints (`gmgn.ai/defi/quotation/v1/...`) free but Cloudflare-guarded, unofficial | Med — could retire the Android automation | **EXPERIMENT** (test official OpenAPI; may have fees/key) |
| **Yellowstone/Geyser gRPC** (Shyft, Triton, Chainstack, QuickNode add-on, Helius LaserStream mainnet) | Realtime | Sub-slot latency vs WS | **No free tier anywhere, verified**: Shyft from $199/mo ([shyft.to](https://shyft.to/solana-yellowstone-grpc)); Chainstack add-on $49/mo for 2 streams, paid plans only ([marketplace](https://chainstack.com/marketplace/yellowstone-grpc-geyser-plugin/)); Triton contact-sales ([docs](https://docs.triton.one/project-yellowstone/dragons-mouth-grpc-subscriptions)); Helius mainnet gRPC = Business $499 ([plans](https://www.helius.dev/docs/billing/plans)) | High — protobuf, plugin filters | **PAID-LATER** (evidence gate: prove WS latency actually costs fills; Chainstack $49 would eat the whole budget) |
| **Moralis Solana** | Intelligence | Little unique | Free 40k CU/day, 1k CU/s (~550 req/day at ~72 CU/req) ([pricing](https://moralis.com/pricing/), [docs](https://docs.moralis.com/get-started/pricing)) | Low | **SKIP** — token metadata/prices/holders duplicate Helius DAS + DexScreener + SolanaTracker; tier too thin to matter |
| **DEXTools API** | Intelligence | Nothing vs DexScreener | Paid in DEXT: ~$75–100/mo equiv + hold 5,000 DEXT ([developer portal](https://developer.dextools.io/), [FAQ](https://info.dextools.io/faq/is-dextools-free/)) | — | **SKIP** — pure DexScreener duplicate, hostile pricing |
| **Photon / BullX / Moby** | Intelligence | Whale feeds, sniping UIs | No public APIs found (Moby is an app w/ 0.75% trade fee, ~18k labeled wallets internal — [moby.win](https://moby.win/)) | — | **SKIP** — closed platforms; their signal reachable via SolanaTracker/GMGN instead |
| **LunarCrush** | X/social trend | Social volume, AltRank, KOL mentions | Pricing/API-limit pages JS-gated, free API tier **unverified** ([pricing](https://lunarcrush.com/pricing/), [dev hub](https://lunarcrush.com/developers/api/overview)) | Med | **PAID-LATER** — and note the installed `opentwitter` skill (6551 API) already covers KOL/tweet-search/trend probes for free; X official API free tier is write-only/useless |
| **Birdeye** | — | — | Already measured near-worthless | — | **SKIP** (confirmed prior finding) |

---

## Addendum 2026-07-11 (late): user-questioned facts re-verified + Solscan

- **Jupiter key question:** keyless is NOT the whole free model. Re-verified at developers.jup.ag/docs/portal/rate-limits: keyless lite-api = **0.5 RPS / 30 RPM**, free portal key = **1 RPS / 60 RPM** on api.jup.ag (60s sliding window, limits per organisation). The free key still doubles throughput — worth signing up; keyless fallback stays the wired default.
- **SolanaTracker quota question:** the free 10k is a **recurring monthly allowance** ("Requests / month" on docs.solanatracker.io/pricing), not one-time credits. The month-roll budget in `memehound/solanatracker.py` is correct as built; 9k guard = a sustainable ~300 calls/day.
- **Solscan Pro API v2 free tier** (user signed up, two keys stored in config.yaml): FAQ-verified **10M CU/month per account, recurring, 1,000 req/60s, v2 endpoints 100 CU** => ~100k req/mo per key, ~200k/mo across both. Verdicts: **holder count** (`/v2.0/token/holders` returns TOTAL holders — the rug tell the RPC top10 read can't see) = **WIRE-NOW**, wired flag-off as the warden's second source (`memehound/solscan.py`, evidence + `warden-holder-drain` mark, never a gate); token meta / account txs / defi activities = **SKIP** (dup of Helius DAS / parsed-tx / DexScreener + tape). **Blocker found by live probe:** fresh keys authenticate (public-api `/chaininfo` 200) but every pro-api v2.0 endpoint answers 401 "Please upgrade your api key level" until the dashboard's **"Activate my API key"** step (free plan, Stripe) is completed on each account — flag stays off until then.

## Category gaps closed / still open

- **Wallet-copy mirror (free logsSubscribe equivalent):** PumpPortal `subscribeAccountTrade` (near-free, pre-parsed) + dRPC free WS (raw). Gap closable at $0.
- **Bundle detection:** biggest genuine gap in the stack. Bubblemaps API (experiment) + trench.bot via existing Telegram ears + SolanaTracker first-buyers as a proxy. No verified fully-free programmatic bundle API exists as of July 2026.
- **Grader candidates:** SolanaTracker leaderboard + wallet PnL/risk endpoints are the only verified-free structured source; Dune for weekly batch. Chain grader stays final arbiter.
- **Token socials verification:** DexScreener token-profiles + Helius DAS already cover this; RugCheck covers authorities. No new wiring needed — SKIP category.
- **Sub-slot latency (Geyser):** costs real money everywhere; defer behind a measured evidence gate.
- **Spend recommendation:** $0 new spend now. The $50 slot stays open; first legitimate claimant would be a Geyser stream, only after WS-latency losses are measured in paper fills.
