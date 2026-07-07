# memehound v2 architecture — LOCKED 2026-07-06

Status: **locked**. Changes to this document require an explicit decision with
evidence. Build target: `v2/` package, developed and battle-tested standalone,
then integrated into v1 stage by stage (§10).

## 0. The party rule (the reason this architecture exists)

We do not need to be first into a token. We must **never miss a token that
moons**. Second or third at the party is fine; absent is not. Consequences:

- Recall beats latency. Coverage and memory beat speed.
- We buy the **ignition**, not the listing (reclaim entries, confirmation).
- Misses are measured daily (autopsy) and every component is judged by its
  contribution to recall, capture, or truth. No exceptions.

Mooners are almost never invisible to us — they are visible and **discarded**.
The enemy is amnesia, not latency.

## 1. Shape

```
EARS (sidecar processes, one per source, crash/ban isolated)
  chain: pumpportal creates · helius mint tape · own wallet WS · raydium/meteora creates
  push:  TG signal channels ×6 · GMGN TG wallet-track (~2k) · Cielo (~50) · X-bridge
  poll:  dexscreener · gecko · gmgn-cli · birdeye · rugcheck
      each ear: durable raw inbox (SQLite WAL) → normalize → emit
        ▼
SPINE  one event contract · dedup with sightings · provenance · journal · replay
        ▼
BOOKS  TOKEN BOOK  (every mint ever · hot/warm/cold/archive · never forgets ·
                    token-level blocks shared by EVERY buy path)
       WALLET BOOK (every interesting wallet · cheap immutable labels ·
                    trader lanes · transport tiers)
        ▼
BRAIN  existing engine (scanner→safety/tape→trader/launch), RAM-first, unchanged shape
        ▼
OVERSEERS  autopsy (daily recall/capture) · analyst · codex · future agent system
```

## 2. Event contract (the interface everything speaks)

```
{kind, source, observed_at, source_time?, mint?, wallet?, sig?,
 fields: {name: {value, source, seen_at, confidence}}, payload}
```

- `kind`: e.g. create, trade, pair_market, safety, cto_signal, fdv_surge,
  kol_buy, whale_print, dev_sold, wallet_wake, nomination.
- Subject = sig, else mint, else wallet. Dedup key = (kind, subject,
  sig | time-bucket). **Every sighting is kept** (source + observed_at);
  only the first fans out to subscribers.
- Overlap is a feature: sightings give (a) a per-ear latency league table,
  (b) cross-source confirmation (source-overlap), (c) evidence to prune ears.

## 3. Provenance (the WYNN rule)

Every field carries `{value, source, seen_at, confidence}`. Merge rule:
higher confidence wins; equal confidence → fresher wins; lower confidence
wins only over an incumbent stale by > 300s. Chain truth > indexed APIs >
parsed alert text. No single provider ever owns a money decision.

## 4. Token Book

- Row per mint, forever: tier, first_seen, last_activity, provenance fields,
  sources seen, sightings, **blocked{reason}**, promotion history.
- Tiers and budgets: **hot** (full enrich, own tape) → **warm** (DexScreener
  batch poll, minutes) → **cold** (hourly liq pulse) → **archive** (no polling,
  row retained). Demotion by inactivity; **never deleted**.
- Re-promotion triggers (any → warm/hot): volume/price acceleration, smart or
  KOL buy, CTO signal, FDV surge, whale print, fresh-wallet cluster, paid-dex
  spend, meta-wave match, source overlap ≥3 within window.
- `blocked` is the Detective/EVA fix: creator/funder-lineage vetoes write
  token-level blocks **here**, and every buy lane (copy, launch, smart-inflow,
  fresh-green, manual) must consult the book before opening.

## 5. Wallet Book

- Row per interesting wallet, forever. Lazy fill: first appearance in
  interesting tape → labeling queue.
- **Immutable cheap labels** (fetched once, ~2-3 RPC): age, first_seen,
  tx_count, funding_class (cex/burner/treasury), funder.
- **Derived labels** (zero RPC, recomputed on new evidence only): insider
  (funding lineage ∩ creator/funder book, same-slot bundle), prior launch
  outcomes (join vs launches.jsonl), volume-quality contribution.
- **Expensive label** (scout funnel, budgeted, unchanged): realized-PnL grade.
- Trader lanes: active-copy / reactivated-whale / open-thesis /
  dormant-alumni / **insider** (5th class: never copyable, most predictive
  token signal, both directions — accumulation and distribution).
- Copy permission = **recent realized edge**. Everything else is watch.
- Transport tiers (wallets earn bandwidth): own WS ≤45 (only tier that can
  trigger entries) → Cielo ≤50 (priority sensors) → GMGN TG ≤2000 (broad
  sensors). Sensor events promote wallets a tier; they never open positions.

## 6. RAM doctrine

Books and hot state are RAM dicts, updated at ingest, snapshot+journal to
disk (atomic tmp+rename). The decision path performs **no disk/DB await,
ever**. Storage (SQLite spine journal, raw inboxes, JSONL) is write-behind
via subscribers. Correlation is materialized at write time in the Books;
the brain reads one assembled row. Offline correlation (features → outcomes)
belongs to overseers over the corpus (Token Book + shadow marks +
launches.jsonl); only promoted verdicts run online.

## 7. Failure ledger (no stalls, only staleness)

A dead source = stale fields with visible `seen_at`, never a blocked loop.

| Failure | Answer |
|---|---|
| WS drop | reconnect w/ confirmed-sub backoff + poll fallback (built) |
| key capped | failover ladder key1→key2→public (built, proven) |
| TG/GMGN ban | ear isolation; sensor tier degrades; chain truth unaffected |
| format drift | raw inbox + replay; per-channel parse-success gauge alarms |
| flood | bounded queues, coalescing, flood guard, visible drop counters |
| ear hangs | per-ear systemd unit + heartbeat; no beat → restart + webhook |
| disk/DB bloat | rotation on memehound.db + inbox caps + df gauge (URGENT) |
| crash mid-write | atomic writes + journals; restart loses seconds |
| poisoned data | provenance + Jupiter entry/exit confirmation + hard vetoes |
| lane exception | lane-level supervision; restart lane, never the loop |
| box dies | nightly backup + journals + 10-min recovery runbook |

Backpressure per class: **raw** is sacred (never dropped; ear pauses intake
under disk pressure), **derived** drops oldest with a counter on the dash,
**decisions** never wait on storage.

## 8. Budgets (rate limits as allocation, not scarcity)

- Gecko 30/min is the only hard capability ceiling → tape only for
  near-entry/open tiers; DexScreener batches (~5.7M mint-checks/day slack)
  own the warm tier; CoinGecko Demo = scarce priority spare (~333/day).
- Helius ≈1M credits/key/mo; WSS 20cr/MB; tape budget enforced 400–800MB/day.
  **Every new Helius consumer displaces one, never adds.** Batching saves
  round-trips, not credits.
- TG latency is fixed ~10–60s (measured) → TG is nominations/features only,
  never entry triggers. Escalation valve: promote the wallet a transport tier.

## 9. Money slots (config changes or new ears — never redesign)

F1 Helius Developer $49: tape ×5 + staked landing (two config numbers).
F2 paid market data: removes Gecko ceiling (tier budget numbers).
F3 gRPC/Yellowstone ear: launch-lane latency → ~0 (one new ear, same contract);
   only if autopsy proves lateness costs captures.
F4 dedicated node + NATS/ClickHouse spine: same contract, plumbing swap.

## 10. Build & integration order

v2 standalone (this package, tested): 1 autopsy → 2 spine (contract,
provenance, dedup/sightings, journal/replay) → 3 Token Book → 4 Wallet Book
→ 5 ears (TG 6-channel + 2k wallet-track + Cielo; then raydium creates).

Battle-test protocol before any v1 wiring: full unit suite green; journal
replay rebuilds Books byte-identical; crash-mid-snapshot recovery; kill-an-ear
staleness (not stall) drill; flood drill with visible drops; soak on live
data read-only.

Then integrate into v1, one seam at a time, each behind a config flag:
(a) trader/launch/copy consult `TokenBook.blocked` (EVA fix, first — smallest
diff, biggest safety win); (b) scanner radar becomes a view of Token Book hot
tier (kills 24h amnesia); (c) feeds.py ears emit spine events alongside
current callbacks (shadow mode → cutover); (d) Store/graded shims to Wallet
Book; (e) sensor tiers wired to trackers. v1 keeps trading throughout; every
stage is revertible by flag.

## 11. Non-goals

No LLM in the hot path. No chain-wide whale firehose before F3 evidence.
No NATS/Kafka/ClickHouse until F4. No entry triggers from parsed alert text.
No silent caps or silent drops — every bound is visible on the dashboard.
