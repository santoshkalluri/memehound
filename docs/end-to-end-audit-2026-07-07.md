# End-to-end audit — 2026-07-07 (~14:45)

Three cold-read agents (v1 hot path; today's new modules; v2 layer + ops)
plus live runtime measurement. GMGN wallet/telegram/cielo internals
excluded (other engineer's lane). Findings verified with file:line
evidence; severity as CONFIRMED unless noted.

## Fixed immediately (same-day bugs in same-day code, commit 55b6d04)

The adversarial re-read of today's modules caught four confirmed bugs that
were actively biasing the ghost A/B:
1. Closed ghost records blocked every re-entry forever — a whole class of
   trades silently missing from the experiment. Fixed: archive + reopen.
2. Adds could fire into a retrace (5x → 3x triggered add-2), violating the
   locked "into strength, never down". Fixed: NEAR_PEAK 0.92 gate.
3. The moonbag tail counted ZERO in the scoreboard — biased *against* the
   concentration thesis under test. Fixed: mark-to-market riding_usd.
4. Fast wallet-history truncated at 100 txs (no pagination) — deep 30-day
   graders silently saw only recent history. Fixed: paginate to caps.
Plus: unbounded ghost state (housekeeping + dust-sweep added), crash-unsafe
opens (force-save), double on_price per sweep (exclude set), wave-queue
rotation. One auditor claim REFUTED: getTransactionsForAddress is real —
live-verified this morning (10 swaps in one call on the free key).

## Bottlenecks (ranked, with measurements)

### B1. The 7–34s "scanner" scan stage = GeckoTerminal pacer serialization
http.py paces gecko at 0.45 req/s process-wide. Every scan: 2 discovery
calls (~4.4s) + up to 10 `gecko_trades` tape calls for the enrich top-10
(~22s serialized worst case). The 240s tape TTL masks it only when the
leaderboard is stable. Options (config-level): cap gecko_trades per scan
below enrich_top_n; enrich tape only for would-be-green tokens; or spend
money slot F2. This is THE scan-latency lever.

### B2. v2 bridge write amplification: ~170 GB/day [other session's WIP file]
bridge.py snapshots EVERYTHING every 60s regardless of changes: 118 MB
tokenbook.jsonl + 4.5 MB blocked.json + … ≈ 125 MB × 1440/day. Grows
linearly with the never-delete book (120k mints in 2 days). Needs
dirty-check + incremental journal + compaction, or archive-tier eviction
from the snapshot. HANDOFF: bridge.py is the other session's active WIP.

### B3. memehound.db: 19.55 GB file, 79.4% dead pages
Retention capped rows at 2,000,100 (working), but journal_mode=delete
never releases pages: 15.5 GB reclaimable by VACUUM. Also 5.8 GB of
.pre-wynn-remove backups + 1.3 GB archive on disk. Needs a maintenance
window (VACUUM locks the DB; daemon must stop ~minutes). USER DECISION.

### B4. Audit write amplification: stale tokens emit a reject row EVERY scan
scanner.py:368-383 iterates the full 24h token registry each scan and
audits `stale-market` per stale token per scan → ~1,900 rows/token/day
(the watchdog's `stale-market x18730`). Continuous flood into decisions
.jsonl + db + bus. Fix: audit the transition once (+ optionally an hourly
count), not every scan. Freeze-sensitive: watchdog/analyst read these.

### B5. `top` viewer is heavyweight
Reads the full 20 MB ledger up to 10×/s (trader.py:380 via app render
paths) and rebuilds a whole Trader object graph per frame/keypress.
Cosmetic CPU/disk burn; fix = cache tail + reuse one passive Trader.

## Not implemented (consolidated; spec = architecture doc)

- Per-ear raw inboxes (SQLite WAL) — no ear processes exist; the bridge
  tails 3 v1 files. The ears journal is one combined file, 7-day prune.
- Tier-driven polling (warm=DexScreener batch, cold=hourly pulse) —
  tiers computed, by_tier() consumed by nothing. Pairs with the idle
  5.7M/day DexScreener capacity.
- Heartbeats/webhooks (no WatchdogSec/sd_notify), per-channel
  parse-success gauges (converters silently return None), flood
  guards/drop counters on intake, 10-min recovery runbook.
- Spine journal/replay DEAD in production (bridge passes no journal_path;
  "v1 files are the journal" breaks on rotation — see next).
- Latency league table computed in RAM, exported nowhere, lost on restart.
- HeliusFirehose + on_program_log/on_trade_logs: fully unwired dead code
  (4th copy of the Program-data decode loop).
- Conviction flow state not persisted → graduated exits partially blind
  right after every restart (M6).
- follow_leader_sell: "off" still lets leader sells penalize conviction
  (config-doc vs code drift, trader.py:513 vs :520).
- config.example.yaml missing all of today's keys (governors, ghost,
  agents, miner).

## Correctness risks worth scheduling

- R1 [other session's WIP]: bridge Tail never reads rotated-out .old
  files — a bridge outage across v1's daily rotation silently drops the
  tail (recall gap; cursor evidence shows rotation resets already occur).
- R2: tick_loop and tracker worker swallow ALL exceptions silently
  (app.py:1437, tracker.py:178) — the fast-exit path can break invisibly.
  Should log + count.
- R3: `_alerted`/`_inflow_alerted` sets never pruned (slow leak +
  re-alert after restart).
- R4: rpc retry paths can double-POST without recounting the day budget
  (over-spend direction only; small).

## Architecture recommendations

- A1: The file-seam pattern (4 pollers, ~90s worst latency) is fine; the
  write side is the limit (B2). The spine cutover subsumes the seams but
  NOT the snapshot amplification — fix that inside the bridge regardless.
- A2: Split the god modules when convenient: app.py 2,501 lines (input/
  render/orchestrate), trader.py 1,248 (entries/exits/persistence/shadow).
- A3: The honeypot/safety gate predicate is re-implemented in 4 places
  (safety.py:249, trader.py:591/1064/469) — one drift away from
  inconsistent entries. Extract one predicate.
- A4: Wave-book verdicts should ALSO book onto Token Book rows as
  provenance fields (current: trader reads wave-book directly; works but
  deviates from the provenance doctrine).

## Questions / handoffs

For the OTHER session (bridge/warden WIP owner): B2 snapshot amplification,
R1 rotation gap, spine journal_path decision, warden monitor-vs-timer
state race on warden-gmgn_tg.json.
For CODEX (via user): none this round — his lane was excluded; the only
adjacent item is that cielo-wallets.txt / gmgn-track-wallets.txt exports
have no production consumer (warden reads transports.json) — confirm
whether his tooling reads the .txt files before anyone deletes them.
For the USER: approve the VACUUM maintenance window (reclaims ~15.5 GB +
5.8 GB of stale backups); approve B4's stale-market dedupe (changes what
the watchdog counts); B1 gecko choice (config trim now vs F2 money later).
