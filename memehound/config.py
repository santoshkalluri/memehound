"""Config loading: config.yaml deep-merged over safe defaults + env overrides."""
from __future__ import annotations

import logging
import math
import os
from copy import deepcopy

import yaml

DEFAULTS = {
    "rpc_url": "https://api.mainnet-beta.solana.com",
    "rpc_url_2": "",   # optional second keyed RPC: failover before the
                       # public node, and carries the tape websocket
    "scan_interval_s": 45,
    "scan_timeout_s": 120,
    # False runs this same maintenance body serially inside discovery. It is a
    # concurrency rollback, not restoration of the pre-Category-1A bot.
    "async_maintenance_enabled": False,
    "maintenance_timeout_s": 120,
    # epoch soft deadline — the always-reach-the-save governor
    # (2026-08-31 night 2: pre-sweep phases ate 75-105s under a
    # saturated Jupiter queue, so the 120s axe kept falling while the
    # exit sweep was inside its own budget — 7/7 epochs died with no
    # done row and no save). Past this many seconds into an epoch the
    # remaining skippable phases are shed by name into the done row and
    # the exit sweep composes down to the time left (floored), so the
    # save + done row always land before the axe. Constraint: None
    # derives 0.75 x maintenance_timeout_s; explicit-or-derived clamps
    # to [30, maintenance_timeout_s - 10].
    "maintenance_soft_deadline_s": None,
    # K2 (2026-09-10): maintenance's own clock. Snapshots are offered at
    # the tail of a discovery epoch, so a provider hung inside
    # scanner.scan() held the bags/prune/leader-keep sweeps for up to
    # scan_timeout_s (120s). When no snapshot arrived within this many
    # seconds the maintenance clock task builds one itself from the last
    # known token map and prices and offers it. None derives
    # scan_interval_s (the normal one-epoch-per-scan cadence, so a
    # healthy loop never sees an extra epoch); 0 = off. Async mode only.
    "maintenance_snapshot_max_wait_s": None,
    # bounded maintenance admission (2026-08-30 live hang): every
    # scheduler/pacer-queued network call made FROM the maintenance
    # epoch waits at most this long at queue admission; a timed-out item
    # is skipped into the remainder and the epoch proceeds. Non-
    # maintenance call paths (the trade path above all) are untouched.
    "maintenance_admission_timeout_s": 10,
    # wall-clock budget for the epoch's position-exit sweep (2026-08-31
    # live starvation: a 40-position book at 10s admission each outruns
    # the 120s epoch axe, so the axe always fell at the same depth and
    # the tail of the book NEVER got a pass). Over budget the sweep
    # stops cleanly; the unserved rest is counted into the remainder and
    # goes first next epoch (least-recently-served order). Clamped >= 5.
    "maintenance_exit_sweep_budget_s": 60.0,
    # wall-clock budget for the epoch's bag-probe phase (2026-09-01
    # measured, 6h / 83 done rows: epoch start -> end of the bag probes
    # p50 81.6s, p90 101.4s of a p50 97.4s epoch, on ~4 admission skips
    # x 10s per epoch plus 429-failed rungs, for 3-8 probes served that
    # came back "unknown" almost every time; the budgeted exit sweep
    # was left the floored remainder and served p50 4 of 37 positions).
    # Over budget the probe loop stops cleanly; the unserved rest is
    # counted into the remainder (bag_served / bag_deferred) and goes
    # first next epoch (least-recently-probed RAM order, a skip under
    # admission counts as probed). A deferred bag is untouched: no
    # verdict, no probe stamp, no dead clock. 0 = off (today's exact
    # probe list, no counters). Intended deployed value: 15.
    "maintenance_bag_probe_budget_s": 0,
    # maintenance price-fill mark reuse (2026-09-01 queue relief): the
    # 1Hz priority loop and the pool ticks stamp `self.prices` through
    # `_merge_price` (`_price_observed_at`); a held mint whose mark is
    # at most this many seconds old is fed to the exit sweep from that
    # mark and left OUT of the epoch's Jupiter price batch — only mints
    # without a fresh mark go to the network. A mint the loop reported
    # stale/unknown never gets its stamp advanced, so it ages out of
    # the window and is fetched as before. 0 = off (today's exact fetch
    # list). Intended deployed value: 5.
    "maintenance_price_reuse_s": 0,
    # round-robin ONE skippable phase per epoch under soft-deadline
    # pressure (2026-09-01: bag-pairs / pool-subs / prune were shed on
    # 216 of 219 epochs in 6h — prune never ran). With this on, the
    # phase whose turn it is (mark-sweep, bag-pairs, pool-subs, prune,
    # rotating; the turn persists in RAM) still runs past the soft
    # deadline, bounded by its own budget and a hard-axe guard
    # (maintenance_timeout_s - maintenance_admission_timeout_s - 5s);
    # the others are shed as before, so each runs at least every 4th
    # pressured epoch. The position-exit sweep is never in the rotation
    # and never skipped. Done-row telemetry gains `phases_served_rr`.
    "maintenance_phase_round_robin": False,
    "enrich_top_n": 10,
    "data_dir": "data",
    "audit": {
        "enabled": True,
        "file": "decisions.jsonl",
        "max_mb": 50,
        "db_enabled": True,
        "db_file": "memehound.db",
        "db_retention_enabled": False,
        "db_retention_max_rows": 0,
        "db_retention_" "archive_dir": "memehound-db-archive",
        "db_retention_batch_rows": 10_000,
        # radar-gate rows are ~85% of production volume; without their own
        # cap they evict the copy/scout/wallet decision trail in hours
        "db_retention_radar_max_rows": 250_000,
        "db_retention_api_max_rows": 250_000,
        "db_retention_gmgn_max_rows": 250_000,
        "db_retention_archive_keep_days": 30,
        # full evidence sheet per (mint, stage) at most once per N minutes;
        # unchanged repeats inside the window are slimmed to a marker.
        # 0 = legacy: full sheet on every row.
        "evidence_dedupe_min": 0,
    },
    "mirror_ws_url": "",   # logsSubscribe-capable 2nd provider (e.g. QN)
    "alchemy": {           # free-tier keys (30M CU/mo each): never the hot path
        "failover_url": "",  # key 1: emergency rung under all trading HTTP
        "failover_url_2": "",  # optional second rung
        "mirror_url": "",    # key 2: parallel wallet+pool WS lane
        "batch_url": "",     # key 3: sweeps/experiments (scripts read this)
        "grader_url": "",    # key 4: holder reads + grading fallback
        # 2026-07-31: neither rider on grader_url was counted at all before
        # this (day_call_budget defaulted to 0 = no metering). Alchemy bills
        # CU, not calls, and getTokenLargestAccounts (holder reads) is far
        # heavier per call than the one CU figure this repo has on record
        # (getTransaction = 40 CU, config.yaml sensor_ladder) — so these are
        # CALL-count budgets, a visibility floor, not a CU-accurate cap.
        # Sized generously so normal operation never binds; if either spend
        # file (data/alchemy-grader-holder-spent.json,
        # data/alchemy-grader-wide-spent.json) approaches its budget, that's
        # the signal to go measure real CU on the Alchemy dashboard, not a
        # sign the ceiling should be raised blindly.
        "grader_holder_day_call_budget": 50_000,   # Enricher.holder_rpc
        "grader_wide_day_call_budget": 100_000,    # scout wide_rpc grading
        "warden_url": "",    # position warden: held-coin safety re-checks
                             # (~17M CU/mo at 6 positions — fits a free key)
    },
    "warden": {              # held-coin safety loop (positionwarden.py):
        "enabled": False,    # entry safety is a snapshot; authorities and
        "interval_s": 120,   # top10 concentration re-checked while we hold
    },
    "event_bus": {
        "enabled": True,
        "subscriber_queue": 5000,
        "db_batch_size": 100,
        "raw_archive_keep_days": 14,
        "raw_batch_size": 50,
        "flush_interval_s": 0.25,
        "raw_archive_enabled": True,
        "raw_archive_dir": "raw",
        "raw_archive_max_payload_bytes": 2_000_000,
    },
    "pricing": {
        "jupiter_cache_ttl_s": 30,     # reuse route prices within one scan burst
        "jupiter_miss_ttl_s": 15,      # brief backoff for 429/no-route mints
        "sol_cache_ttl_s": 60,
        "sol_failure_retry_s": 15,     # don't let wallet bursts hammer SOL price
        "max_fill_mints_per_scan": 40, # open positions first, then due shadow marks
        "shadow_fill_mints_per_scan": 10, # extra legacy shadow allowance
    },
    "radar": {
        "min_liquidity_usd": 8000,
        "max_age_min": 720,
        "min_vol_m5_usd": 500,
        "max_stale_s": 180,
        # re-examine (2026-07-15): a mint rejected pre-enrichment on a stale
        # snapshot gets one forced full look when its day-move crosses this,
        # once per TTL — MEMEDb was drive-by-rejected then did +31,582% unseen.
        "re_examine_day_pct": 500,   # chg_h24 that earns a fresh look (0 = off)
        # old-but-alive waiver: age gate stands down for coins with a real
        # pool AND live volume (the Jimothy/TROLL revival class). 0 = off.
        "old_alive_min_liq_usd": 0,     # deploy 25000
        "old_alive_min_vol5_usd": 2000,
        "re_examine_ttl_h": 6,       # don't re-examine one mint sooner than this
    },
    "score": {
        "green_safety": 60,
        "green_momentum": 45,
        "yellow_safety": 40,
        "min_organic_green": 40,    # tape below this can't go green (None = unknown, allowed)
        "organic_unknown_passes": True,  # legacy: tape-unknown passes the
                                    # manufactured-tape check on tape-GATED
                                    # lanes (fresh-green); radar verdict
                                    # keeps unknown-not-guilty either way
        "first_seen_anchor": True,  # dock momentum when price ≥10x our first
                                    # sighting (bought febu at 10x above first
                                    # sight, unaware)
    },
    "honeypot": {
        "probe_sol": 0.1,
        "min_roundtrip_pct": 70,
    },
    "tracker": {
        "websocket": True,
        "ws_max_subs": 25,
        "watch_tier_max": 0,      # extra profitable graded wallets streamed watch-only (0=off; deploy sets 500)
        "watch_tier_active_days": 0,  # 0 = legacy lifetime-net_sol ranking.
                                    # >0: wallets with a walked event within
                                    # this many days rank first — live seats
                                    # go to wallets that still trade, not
                                    # retired legends (deploy sets 7)
        "watch_tier_trial_days": 7,  # fair-trial window: freshly graded
                                    # wallets with no walk history yet (new
                                    # imports) count as live until judged
        "watch_tier_max_churn": 0,  # sticky seats: qualifying incumbents
                                    # keep their seat; at most this many
                                    # better newcomers displace per restart
                                    # (0 = no stickiness, full re-sort)
        "watch_on_helius": True,    # rollback path. false moves watch-only
                                    # membership to GMGN; roster/slow/sensors
                                    # remain on Helius
        "watch_votes_from_gmgn": False,  # separately armed vote-only reader
        "gmgn_watch_export": "",   # atomic collector membership file;
                                    # empty -> data/gmgn-watch-wallets.txt
        "poll_interval_s": 15,      # cadence when websocket is down
        "fallback_poll_s": 180,     # relaxed cadence when websocket is live
        "poll_floor_s": 1.2,        # sweep floor between wallet polls (legacy;
                                    # binds when roster > fallback/floor wallets)
        "pool_ws_mb_per_day": 0,    # pool-feed byte budget (0 = ungoverned
                                    # legacy; deploy sets 3000)
        "sensor_tx_per_day": 0,     # watch-only (priority>=50) tx-fetch cap
                                    # (0 = uncapped legacy; deploy sets 6000)
        "sensor_ladder": [],        # overflow rungs for sensor-tier fetches
                                    # once sensor_tx_per_day is spent:
                                    # [{name, rpc_url, tx_per_day}] — each
                                    # rung is its own restart-proof day
                                    # governor ([] = off legacy: drop)
        "sensor_wallet_tx_per_day": 0,  # per-wallet daily fetch cap inside
                                    # the sensor tier (0 = off; deploy sets
                                    # ~400 — top-20 bots are 57% of demand)
        "max_tx_per_poll": 6,
        "leader_fetch_per_min": 60, # part 5 (2026-09-25): copy leaders
                                    # (priority < 50) ride their own fetch
                                    # lane at this many signatures a minute
                                    # a wallet; over it a leader's row is
                                    # DELAYED (owed), never dropped. 0 = the
                                    # shared 12/min guard for leaders too
        "min_sol_amount": 0.1,
        "max_event_age_s": 0,       # event-age gate (1C late events): a
                                    # BUY/SELL whose chain time (blockTime)
                                    # is older than this is marked stale —
                                    # still emitted for holdings bookkeeping,
                                    # never copied/quorum'd/leader-exited.
                                    # ts unknown = not stale. 0 = off legacy
                                    # (a 7-day-old poll-sweep BUY was booked
                                    # as a live copy 2026-08-24); deploy
                                    # intent ~180 (= fallback_poll_s)
        "missing_blocktime_is_stale": True,  # 2026-09-09 (1C hole): an event
                                    # whose blockTime is missing (ts 0) was
                                    # read as FRESH and could open. True: the
                                    # age is never guessed — marked stale,
                                    # audited "age-unknown", holdings only.
                                    # Only acts while max_event_age_s > 0.
                                    # Measured 09-09: 0 of 317,012 parsed
                                    # events (7d) and 0 of 376 live cursors
                                    # lacked a blockTime.
    },
    "grade": {
        "cache_enabled": True,      # wallet event cache: never fetch immutable
        "cache_file": "wallet-events.db",   # chain history twice
        "rpc_url": "",              # optional separate RPC for offline imports
        "spare_keys": 0,            # revalidation police: spare Helius keys to
                                    # claim from the keyring (0=off; month-paced
                                    # rations, see revalpool.py)
        "spare_key_monthly_credits": 1_000_000,  # free-tier Helius pool per key
        "wallet_timeout_s": 75,     # one slow wallet cannot stall the batch
        "wallet_retry_timeout_s": 180,  # one bounded longer retry for slow wallets
        "timeout_retries": 1,
        "tx_batch_size": 5,         # jsonParsed getTransaction payloads are big
    },
    "scout": {
        "winners_to_sample": 4,     # already-pumped tokens to pull sellers from
        "winner_min_chg_pct": 80,   # winner = +this% h24 (or half of it h1)
        "winner_min_liq_usd": 15000,
        "txs_per_winner": 15,
        "birdeye_every_min": 90,    # birdeye channel cadence (CU budget is monthly)
        "gmgn_every_min": 45,       # GMGN smart/KOL wallet nomination cadence
        "pairs_to_sample": 3,
        "traders_per_pair": 12,
        "grade_per_run": 16,
        "wide_per_run": 0,
        "swaps_per_wallet": 20,
        "min_closed_trades": 4,
        "min_win_rate": 0.55,
        "min_net_sol": 0.5,
        "max_wallets": 40,
        "max_sensors": 20,        # watch-only near-misses; no copy entries
        "slow_min_hold_min": 180,   # slow candidate: median closed hold >= 3h…
        "slow_min_bags": 2,         # …OR this many live moonbags (kept >=25%, 2h+)
        "slow_max_wallets": 8,      # slow roster cap — separate from the fast 40
        "slow_style_door": False,   # slow lane admits (and, via the save-path
                                    # enforcement, KEEPS) only genuinely slow
                                    # style: patient median hold, or bags AND
                                    # a non-scalper closed record; also arms
                                    # cap+style pruning in Store.save (the
                                    # merge-read never pruned slow — 22 seats
                                    # in an 8-cap lane). False = legacy: bags
                                    # alone admit, save never prunes.
        "slow_bag_min_hold_min": 30,  # style door only: bags evidence counts
                                    # when median closed hold >= this (the
                                    # kicked scalpers ran 0.3-4.1 min)
        "grade_live_sol_price": False,  # entry-mcap SOL→USD at the LIVE price
                                    # (sources.sol_price) instead of the legacy
                                    # $160 constant; the $50k/$150k earliness
                                    # buckets stay fixed dollar thresholds.
                                    # False = today's behavior exactly.
        "grade_real_supply": False,  # entry-mcap uses each mint's REAL supply
                                    # (data/mint-supply.json, harvested from
                                    # radar snapshots); pump.fun's 1e9 ONLY
                                    # for …pump mints; unknown supply → the
                                    # mint resolves nothing, <3 resolvable →
                                    # entry_mcap_med None (ranked neutral).
                                    # False = blanket 1e9, today's behavior.
        "watch_near_miss_only": False,  # watch-tier door: seats only for
                                    # graded near-missers (the existing
                                    # 2-of-3-bars `near` verdict); below
                                    # near-miss = not watched, not streamed.
                                    # Ranking key UNCHANGED (net_sol; owner
                                    # ruling 08-11). False = legacy: every
                                    # profitable graded reject may seat.
        "watch_evict_margin": 0.25, # (door only) an incumbent seat falls
                                    # only to a challenger scoring >= this
                                    # much higher (0.25 = +25%) — window
                                    # noise alone can't flip seats
        "preserve_entry_mcap": False,  # B3 (audit -grading §8): a re-grade
                                    # that computes no entry-mcap PRESERVES
                                    # the stored entry_mcap_med instead of
                                    # wiping it to None (revalidation and
                                    # import/ear/bench re-grades never call
                                    # early_entry_mcap — 152/152 roster rows
                                    # had lost their profile). False =
                                    # legacy wipe, today's behavior exactly.
        "bench_enabled": False,     # B1: grading rejects + tier demotions
                                    # (roster/slow/sensors/watch) join
                                    # data/bench.json for scheduled re-tests
                                    # every 3-4 days (jittered per wallet;
                                    # 10 straight fails → monthly; any pass
                                    # fully re-enters). Benched wallets get
                                    # no tracking/streaming/votes. False =
                                    # legacy: rejects/demotions vanish.
        "bench_grades_per_day": 400,  # bench sweep's OWN persisted daily
                                    # ration (governor, not meter — counter
                                    # survives restarts); spends only
                                    # reval-pool spare-key rations, never
                                    # the paid key. The 100k master
                                    # governor is Phase C.
        "career_min_net_sol": 10.0, # B2 career memory: a wallet whose
                                    # STORED history (grade-history files +
                                    # wallet-events.db) shows net >= this…
        "career_min_closes": 30,    # …over >= this many closed trades
                                    # lifetime is a CAREER wallet: failing
                                    # a re-grade sends it to the bench
                                    # tagged veteran, never anything
                                    # harsher. Zero API cost (disk only);
                                    # rides scout.bench_enabled.
        "master_grading_governor": False,  # C1 (plan §7): ONE shared daily
                                    # call budget across EVERY grading line
                                    # (roster reval, bench, watch, dune/
                                    # gmgn/import lists, hunt, miner drip);
                                    # counter persists restarts (data/
                                    # grading-spent.json), hourly pro-rata
                                    # accrual, priority shed order roster >
                                    # bench > watch > lists > hunt > miner
                                    # (miner first, always). False = no
                                    # shared cap, today's behavior exactly.
        "grading_day_call_budget": 100_000,  # the master governor's day
                                    # (owner-set hard number, plan §7)
        "hunt_day_share": 0.15,     # C3(a): the hunt (winner channel) may
                                    # spend at most this fraction of the
                                    # master governor's day (~50% -> 15%,
                                    # plan §5). Binds only with the master
                                    # governor armed.
        "cohort_tagging": False,    # ENDED 2026-09-25 (load() pins False).
                                    # C5: every copy open/close row gets
                                    # its leader's source cohort stamped
                                    # ("incumbent" = seated before the
                                    # overhaul deployed / "plan" = bench
                                    # comeback, miner find, near-miss
                                    # door / "other"), via a once-written
                                    # deploy marker (data/plan-deploy-
                                    # marker.json) + seat-time provenance
                                    # stamps. The plan's pre-registered
                                    # verdict instrument (checkpoint
                                    # +14d, verdict +28d). False = no
                                    # marker, no stamps, rows unchanged.
        "miner_drip": False,        # C4: the wallet-miner's collected
                                    # library (data/coin-winners.jsonl)
                                    # drips through the judge — deduped
                                    # against graded.json + the permanent
                                    # grade history BEFORE any call, on
                                    # spare keys only, at the master
                                    # governor's LOWEST priority (sheds
                                    # first). via="miner" provenance on
                                    # every record. Collection untouched.
                                    # False = the library stays unread.
        "miner_grades_per_day": 2250,  # the drip's OWN persisted daily
                                    # ration (data/miner-drip-spent.json,
                                    # survives restarts — house rule);
                                    # the 2,000-2,500/day band's middle.
        "hunt_reaim": False,        # C3(b) — gate PASSED (hunt-band-
                                    # backtest-2026-08-12): the winner
                                    # channel samples coins gaining
                                    # [hunt_band_min_pct, hunt_band_max
                                    # _pct] instead of the top-of-book
                                    # +1,830-2,000% dead zone (3.2% pass
                                    # vs 6.4%); smallest gain first
                                    # (monotone gradient), 2,000% stays a
                                    # hard cap. False = legacy top-sort.
        "hunt_band_min_pct": 100,   # re-aimed band floor (plan §5)
        "hunt_band_max_pct": 500,   # …and ceiling. APPROVED FALLBACK if
                                    # the channel starves: widen to 1000
                                    # (500-1,000% measured 6.2%, n=1,048).
                                    # Clamped to the 2,000% hard cap.
        "grade_on_spares": False,   # C2: grading walks (run_scout
                                    # discovery, grade_wallets imports/
                                    # ears/dune/miner) ride the reval-pool
                                    # spare Helius keys (gTFA fast path
                                    # intact) with the Alchemy grader key
                                    # as overflow; the paid key becomes a
                                    # LAST RESORT for roster-priority work
                                    # only (revalidate keeps it as final
                                    # fallback) — never routine. Pool +
                                    # overflow dry = non-roster work sheds.
                                    # False = today's routing exactly.
        "auto_every_min": 20,       # rerun scout inside `watch` this often (0 = off)
        "ear_grade_per_run": 0,     # ear-arrival grading batch (0 = off): never-
                                    # judged TG/Cielo wallets from the bridge's
                                    # ear-ungraded export, graded on grade.rpc_url
        "ear_grade_every_min": 60,  # ear grading cadence
        "adopt_per_cycle": 0,       # ceiling on roster adoptions per scout
                                    # cycle across both adoption sweeps
                                    # (import + stranded discovery passers);
                                    # 0 = no ceiling — legacy-faithful: the
                                    # old code never counted adoptions, its
                                    # 1-2/cycle pace was the loop shape
        "regrade_after_h": 24,      # don't re-grade a wallet sooner than this
        "revalidate_after_h": 6,    # tracked wallets re-earn their spot this often
        "demote_strikes": 2,        # failed revalidations before demotion
        # insider screen (2026-07-15): a graded winner earns a roster/leader
        # spot only if its record isn't a manufactured insider book. Screens
        # at RECRUITING (not every grade) from cached data. Unknown abstains.
        "insider_screen_enabled": True,
        "insider_ring_frac": 0.5,      # >this share of profit from one creator
                                       # family = a captive book, not a trader
        "insider_min_mints_resolved": 3,   # need this many profit mints with a
                                           # known creator before judging rings
        "sniper_max_latency_s": 10.0,  # median buy <this many s after mint
        "sniper_min_coins": 5,         # …across this many coins = sniper (eyes
                                       # only: keep as sensor, never roster)
        # early-entry profile (2026-07-15): recruit for EARLINESS, not headcount
        "early_profile_bonus": True,   # rank candidates by net_sol × earliness
    },
    "copy": {
        "enabled": True,
        "base_sol": 0.1,
        "max_sol_per_trade": 0.25,
        "manual_buy_sol": 0.1,      # default stake for the page-3
                                    # `buy <mint>` command (paper)
        "max_open_positions": 40,   # concurrent ceiling; capital and feed
                                     # health still govern admission
        "paper_max_open_positions": 40,
        # VIP slots (2026-07-15): the golden signal (convergence) must never
        # wait behind stale drifting positions. A roster leader bought
        # SOLdiers 15min after birth; all 8 seats were squatted (3 by ONE
        # leader) — 15+ "max-open" refusals across 5h, the eventual entry
        # came 24min late at ~$900k and stopped out -$23. So: reserve seats
        # for convergence (experiments cap at max-reserved), let convergence
        # evict the weakest drifting experiment on arrival, and cap any one
        # leader to N concurrent copies.
        "reserved_convergence_slots": 0,   # deploy 2
        "max_positions_per_leader": 0,     # deploy 2 (0 = off)
        "daily_sol_budget": 1.5,       # live-trading daily cap
        "paper_daily_sol_budget": 25.0, # simulator cap; keep paper hunting
        "paper_budget_ration": "none", # "hourly" = accrue the paper budget
                                       # through the local day (no burning
                                       # it all by breakfast); deploy hourly
        "paper_ration_borrow_h": 0,    # hourly ration may borrow this many
                                       # hours of budget ahead (same daily
                                       # total, smoother morning — the lane
                                       # rode the accrual line pinned 00:00-
                                       # 12:00 on 07-28). 0 = legacy;
                                       # deploy 2
        # pile-in override (the Jimothy fix): accumulated team evidence may
        # punch through OPS gates (slot caps, cooldown, sensor-only). Safety,
        # rug, breaker, slip and chase gates are never overridden. Measured
        # on 10d of refusals: >=4 wallets/60min -> median 1.36x at 4h.
        "conviction_override": False,  # deploy true
        "conviction_min_wallets": 4,   # distinct cluster-deduped buyers
        "conviction_min_roster": 2,    # roster-grade among them (sensors
                                       # second, never lead)
        "conviction_window_min": 60,
        "conviction_max_per_day": 6,
        "conviction_sensor_waiver": 0, # >=N independent sensors waive the
                                       # roster leg (0=off; deploy 8)
        "conviction_burst_veto": True, # refuse piles that land pairwise <=2s
                                       # (bundle, not a team: 100% died)
        "conviction_fresh_min": 15,    # quorum must have formed this recently
        # transfer test: stop copying a leader whose copies cost US real
        # money in the trailing window, regardless of his own record.
        # 0 = off. Deploy 10.
        "transfer_test_max_loss_usd": 0.0,
        "transfer_test_min_closes": 10,
        "transfer_test_window_d": 7.0,
        # accum-confluence paper lane + hold-share boost (audit 2026-07-24)
        "accum_paper": False,          # deploy true: 39% moon10 measured
        "accum_per_day": 6,
        "accum_size_sol": 0.06,
        "hold_share_boost": 1.0,       # deploy 1.25: >=50% of buyers still
                                       # net-holding lifts moon10 15%->21%
        "max_pct_of_m5_vol": 2.0,
        # pool-depth stake cap (deploy 1.0): stake <= this % of the entry
        # pool, applied AFTER every conviction multiplier. Conviction sizes
        # belief; the pool sizes the exit. 0 = off. A curve-phase liquidity
        # of 0 is unknown, not thin — the cap skips it rather than sizing to
        # zero (HOPIUM 2026-07-14).
        "max_pct_of_pool": 0.0,
        "convergence_window_min": 30,
        "convergence_boost": 1.5,
        # refusal-only convergence entry gates (2026-07-29). Both 0 = off =
        # byte-for-byte legacy; armed in config.yaml. No sizing, no sells,
        # no other lane reads these.
        "convergence_red_candle_m5": 0.0,  # skip the entry when tok.chg_m5 <=
                                    # this (negative) bar — the retrace-dip
                                    # class cost ~$90/48h; KOSPI -23 / Ciel
                                    # -33 / UNDERDOG -21 all 07-29, all
                                    # stopped within minutes (deploy -20.0)
        "convergence_min_age_min": 0.0,  # coin must be at least this many
                                    # minutes old (birth age; graduation age
                                    # only when birth unknown) — minihard
                                    # 07-29 entered 35s after launch, -$31
                                    # in 46s (deploy 3.0; RETCATE at ~4 min
                                    # birth age still passes)
        "convergence_size_mult": 1.0,     # concentration sizing (deploy 3.0)
        "stier_diamond_size_mult": 1.0,   # S-tier diamond-led copy (deploy 1.5)
        "sensor_quorum": False,           # let a sensor (watch-only) wallet
                                          # COMPLETE a convergence pair with a
                                          # roster leader; never a solo copy
        "max_sol_per_trade_convergence": 0.0,  # lane-aware per-trade cap for
                                          # convergence; 0 = global cap
        "max_sol_per_trade_stier": 0.0,   # ...and S-diamond copy; 0 = global
        # crowd-in sizing (backtest 2026-07-28, 190 post-fix entries):
        "crowd_in_sol_half": 0.0,   # >= this much tracked SOL already in the
                                    # convergence window halves the stake —
                                    # crowd already in, we're last in line
                                    # ($0.35/pos vs lane $3.24). 0 = off/legacy
        "width3_boost": 1.0,        # independent quorum EXACTLY 3 wide at
                                    # entry sizes up ($5.54/pos best cell);
                                    # never scales wider — 4+ measured worse.
                                    # 1.0 = legacy (deploy 1.5)
        # RE-LOOK lane (2026-07-15, the 4th trigger — "FAFO on paper"): the
        # bot sees a runner early and refuses it for good reasons, then never
        # re-looks after it proves itself (febu/HOPIUM/HBULL/csdncijsnd/
        # TrumpCoin — brain green at $117k, we entered at $414k). This lane
        # re-enters a green coin from the memory book via 3 branches:
        #   stack    — confluence >=2 families + age <=Nh + phase ok + organic
        #   cleaned  — refused earlier for safety/authorities, now clean+green
        #   survivor — an insider-survivor mark exists + now green
        # Guess thresholds now; the lane's own ledger tunes them later. Every
        # safety gate still applies; NO regime gate yet (shadow-marks so a
        # gate can be armed from evidence).
        "re_look_paper": True,
        "re_look_size_sol": 0.06,       # flat probe size
        "re_look_max_open": 2,          # concurrent re-look positions
        "re_look_per_day": 8,           # daily entry cap (persisted counter)
        "re_look_ration": "day",        # "hourly" = cap accrues pro-rata over
                                        # the local day (legacy "day" = flat)
        "re_look_stack_max_age_h": 6,   # "stack" branch: graduation-aware age
        "re_look_min_organic": 40,      # "stack" branch: tape floor (unknown fails)
        # EXPLORATION budget: a regime-parked lane may still take this many
        # real paper probes/day at min size, tagged ":explore", so its gate
        # re-arms from real outcomes instead of only passive marks. Worst
        # case 3 lanes x 2 x 0.05 = 0.3 SOL/day. Code default 0 (parked means
        # parked) — deploy sets 2 in config.yaml.
        "explore_probes_per_day": 0,
        "explore_size_sol": 0.05,
        "require_safety": 45,
        "slippage_bps": 250,
        "sim_haircut_pct": 1.5,
        "max_entry_slip_pct": 10,   # skip copies filling >10% over the leader
        "solo_copy_size_mult": 1.0, # plain solo copies stake mult (deploy 0.5:
                                    # scalp-copies leak, runners pay)
        "max_chase_m5_pct": 30,     # don't copy a leader chasing a +30% 5-min candle
        "second_look": True,        # re-examine slip/chase skips: 310 graded skips
                                    # had median -34.8%@1h (guards right) but 14
                                    # went 2x+ with zero second look (febu)
        "second_look_min_wait_min": 30,  # wait at least this long before re-looking
        "banned_leaders": [],       # owner blocklist (2026-08-14): wallets here
                                    # never trigger or book an entry — solo copy
                                    # AND convergence booking (the timed mute
                                    # below never sees convergence). They stay
                                    # tracked/watched and still count in
                                    # quorums. [] = legacy (feature dark).
        "mute_after_losses": 3,     # K straight losing copies mutes the leader…
        "mute_hours": 12,           # …for this long (shadow keeps measuring)
        "muted_size_mult": 0.5,     # muted leader trades at this size: copy-muted
                                    # graded IDENTICAL to copy-taken (hit 0.40 vs
                                    # 0.42, median -3.2% vs -3.7%, n=129) — the
                                    # mute filtered nothing. 0.0 restores the skip.
        # copy grade (Category 3 part 4a/4b, 2026-09-25): did copying this
        # leader make US money? Built from our own fills in the ledger over
        # copy_grade_window_d days; fewer than copy_grade_min_closes copies
        # = small sample, the scout grade rules. Fails at or below
        # copy_grade_fail_pct mean %/close (the 30-day median of graded
        # leaders, the midpoint of the plan's thirds -1 / -11), or
        # copy_grade_fail_pct_fast for a leader whose own median hold is
        # under copy_grade_fast_hold_min (we are too slow to follow
        # flippers: under 5 min lost 6-13% per copy, over about broke
        # even). A loss under copy_grade_min_loss_usd (the transfer test's
        # bar) never fails the grade. copy_grade_demote moves a failing
        # LEADER to sensor (reason copy-grade:<why>); it comes back after
        # copy_grade_comeback_marks scored shadow marks that would have
        # passed the same bar. The gate refuses a failing leader in every
        # lane whether or not it was demoted. See memehound/copygrade.py.
        "copy_grade_window_d": 30.0,
        "copy_grade_min_closes": 10,
        "copy_grade_fail_pct": -5.0,
        "copy_grade_fail_pct_fast": -2.0,
        "copy_grade_fast_hold_min": 5.0,
        "copy_grade_min_loss_usd": 10.0,
        "copy_grade_every_min": 60,
        "copy_grade_demote": True,
        "copy_grade_comeback_marks": 10,
        "whale_fomo_paper": True,   # PAPER lane: big independent money, no smart
                                    # wallets — whale flow was measured everywhere
                                    # but no entry rule used it (phase alone: 0.40)
        "convergence_window_wide_min": 45,  # measurement-only wide window:
                                    # convergence is the only above-coinflip
                                    # signal (0.67 hit, n=6); shadow-scores
                                    # whether 45min keeps the edge before trading it
        "smart_inflow_paper": True, # PAPER lane: buy when the trader DB piles in
        "min_inflow_proven": 2,     # …requiring this many proven DB wallets
        "breakeven_at_pct": 50,     # once up this much, stop-out at entry, not -35%
        "slow_copy_paper": False,   # PAPER lane: copy day-scale wallets from the
                                    # slow roster with day-scale exits — the 2s
                                    # copy lag costs nothing on a 2-day hold
                                    # (slow cohort 76% profitable vs 53% fast,
                                    # measured 2026-07-14)
        "slow_size_sol": 0.05,      # flat probe size per slow copy
        "slow_max_open": 2,         # concurrent slow positions (they hold days)
        "fresh_green_paper": True,  # paper-only strategy: buy brand-new greens
        "fresh_green_max_age_min": 30,
        "fresh_green_age_from": "graduation",  # graduation = age from the
                                 # curve→pool flip when observed (HOPIUM
                                 # dead-zone fix); "creation" = legacy birth age
        "fresh_green_old_alive": False,  # age gate stands down for old-but-
                                    # ALIVE greens on the radar's
                                    # old_alive_* bars (16 revival coins at
                                    # liq>=25k+vol5>=2k went median 1.55x in
                                    # 4h, none below 1.0x; ORANGECOIN alone
                                    # ate 1,121 age refusals in one day)
        "fresh_green_symbol_cooldown_h": 4,  # a fresh-green loss on ticker X
                                    # blocks new mints with the same ticker:
                                    # relaunch waves (USOH x8 distinct mints,
                                    # 2026-07-12) are per-mint-cooldown blind
        "strategy_timeout_s": 20,   # a slow entry check must not stall radar
        "regime_min_hit": 0.35,     # autonomous lane parks below this hit rate
        "regime_lookback": 12,      # ...measured over this many recent signals
        "min_regime_samples": 6,    # no autonomous entries before this evidence
    },
    # mooner flag (2026-07-22 research): record-only alerts, never trades.
    # T1: min_wallets distinct tracked buys in wallet_window + organic tape
    # or accum phase (34% -> 10x measured). T2: curated handle first mention
    # or min_handles distinct X voices (42% mooned out-of-sample).
    "mooner": {
        "enabled": False,              # deploy true
        "min_wallets": 5,
        "wallet_window_min": 180,
        "min_handles": 3,
        "handle_window_min": 360,
        "discord_per_hour": 6,
        "voice_per_handle_day": 0,     # trusted-voice flags per handle/day
                                       # (0=off; deploy 3)
        "x_first_per_day": 0,          # ENDED 2026-09-25 (load() pins 0).
                                       # exp 5: forced looks/day when X
                                       # speaks before any tracked wallet
                                       # (0=off; deploy 20)
    },
    # mooner-net census (2026-08-14, secondbooks audit #5): a "catch" is our
    # FIRST buy within this many minutes of the first mark that put the coin
    # over the mooner bar; later buys report as "late", never in the %.
    "moonernet": {
        "catch_window_min": 15,
    },
    # cross-chain attention (2026-09-05, the PONS lesson): record-only
    # Discord alert when >= min_handles DISTINCT X handles name the same
    # non-Solana token inside window_min. The bot cannot trade these
    # chains; the alert exists so the human sees what the feed saw (PONS:
    # $26.5M on 08-04 with 9 handles in 80 min, then ~20x, and nobody was
    # told). Off by default = kolbook's Solana path byte for byte.
    # GMGN X bridge token enrichment (2026-09-05). The direct collector's
    # rows carry chain / CA / mcap only when GMGN attached a token object
    # to the tweet (~15% of rows, measured every hour of the last 48h);
    # the rest arrive with all three None even when the text names a CA.
    # With this on the bridge reads CAs out of the tweet text and resolves
    # them through DexScreener's free multi-chain token endpoint (chainId
    # "robinhood" confirmed for Robinhood Chain, probe 2026-09-05), then
    # stamps token_chain / token_address / symbol / token_market_cap +
    # enrich_src on the row. Collector-provided fields are never
    # overwritten. Off = the bridge rows byte for byte as today.
    "gmgn_x": {
        "enrich_enabled": False,       # deploy true
        "enrich_per_min": 30,          # DexScreener calls/min cap; over it
                                       # rows ride through un-enriched
                                       # (never blocks the bridge)
        "enrich_cache_file": "x-token-cache.json",   # under data/
        "enrich_mcap_ttl_s": 600,      # mcap refresh window
        "enrich_meta_ttl_s": 86400,    # chain/symbol + miss memory
        "enrich_cache_max": 20000,     # entries kept (oldest evicted)
    },
    "attention": {
        "crosschain_enabled": False,   # deploy true
        "min_handles": 3,              # distinct screen_names in the window
        "window_min": 180,
        "per_hour": 4,                 # Discord pings/h; overflow stays in
                                       # audit + data/crosschain-attention.json
        "cooldown_h": 24,              # per (chain, CA-or-symbol)
        "chains": ["robinhood", "eth", "bsc", "base"],   # never "sol"
        "min_mcap": 0,                 # rows under this mcap never count
                                       # (0 = off). Archive sweep 09-05:
                                       # 3 handles/0 floor = ~300/day; 8
                                       # handles/$5M = ~12/day, PONS kept
    },
    "exits": {
        "take_profit_pct": 100,
        # micro-bag (2026-07-24 backtest: +28% book, red ~flat): a micro-cap
        # FULL exit keeps a trailed remainder. 0 = off (deploy 25000).
        "micro_bag_liq_max": 0,
        "micro_bag_frac": 0.12,
        "micro_bag_trail_pct": 40,
        # bag route-probe (2026-08-05): Jupiter's batch price API does not
        # index most micro-caps, so bags went dark and the 24h rule zeroed
        # LIVE coins. Missed bags get a router quote instead — rationed,
        # because quotes are per-mint where prices are batched.
        "bag_probe_interval_min": 10,   # re-probe one bag at most this often
        "bag_probe_max_per_scan": 25,   # per-cycle quote budget (0 = off)
        "bag_dead_after_h": 24,         # VERIFIED no-route for this long = $0
        # bag fast feed (2026-08-05): bags above this USD value join the
        # POSITION-grade price path — pool WSS subscription, tick-loop
        # re-price, trail evaluated on the fresh print in the same pass.
        # Below it a bag keeps the cheap periodic sweep. Value-weighted
        # attention: a dust bag that appreciates past the line is promoted
        # automatically on the next scan. 0 = off (legacy; deploy 2.0).
        # Measured cost 2026-08-05 on the live node: a BAG pool sub streams
        # 0.0-1.1 MB/day (26 bag pools, 7 min: 42 kB total) against 91.1
        # MB/day for a POSITION pool sub — the tier is ~1/90th the bytes.
        "bag_fast_feed_min_usd": 0.0,
        "bag_fast_feed_max_subs": 24,   # hard slot cap for the bag tier
        "bag_fast_route_min_s": 60,     # per-mint throttle on the tick-path
                                        # router quote for unindexed bags
        # third-strike bag (CATE/YOTS 2026-08-04): a mint opened >=N times
        # in 7 days keeps a bag on every normal full exit, any pool size.
        # 0/0.0 = feature dark (deploy 4 / 0.30).
        "third_strike_min_opens": 0,
        "third_strike_bag_frac": 0.0,
        "third_strike_max_bags": 25,
        # most winners peak below +100% and banked NOTHING (capture-of-peak
        # 0.15, autopsy 07-10): an earlier quarter banks the mid-size runs
        "early_tp_pct": 40,
        "early_tp_frac": 0.25,
        # conviction trim/fade may only take profit — selling red on "fading
        # conviction" locked in noise losses (febu: 3 red fades, then 10x)
        "fade_in_profit_only": True,
        # blow-off bank (promoted from the ghost 2026-07-14, user approved):
        # a buying frenzy while in profit IS the top, not the start — winner
        # study 2026-07-11: vol5>=50k at the +50% mark had 0/24 winners
        # continue to 3x. Sell half INTO the frenzy, trail the rest tight.
        "blowoff_bank": False,
        "blowoff_min_pnl_pct": 40,   # never below the first banking rung:
                                     # the tell was measured at the +50% mark;
                                     # a frenzy on a fresh +2% entry is the
                                     # entry's own ignition, not a top
        "blowoff_trail_pct": 25,     # ghost LADDER_BLOWOFF_KEEP = 0.75
        "trail_pct": 30,
        "stop_loss_pct": -35,
        "max_hold_min": 360,
        # MAX-AGE sweep (owner rule 2026-09-03: "max hold time is 20 days —
        # no reason in having dead bags more than 40 days"). max_hold_min
        # above only runs on a FRESH mark inside the exit ladder, so a coin
        # with no price never reaches it (18 of 39 positions and all 330
        # legacy bags were past 20 days on 09-03). The sweep runs in the
        # maintenance epoch, oldest first, through the normal paper exit
        # truth (exact quote; verified no-route books $0). 0 = off
        # (deploy 20 / 20).
        "max_age_days": 0,
        "bag_max_age_days": 0,
        "max_age_per_epoch": 5,       # age closes attempted per epoch, so
                                      # Jupiter is not flooded (shared by
                                      # positions and bags; positions first)
        "unquotable_after_h": 24,     # a holding past its age whose exit
                                      # has been pending on Jupiter-side
                                      # UNKNOWN answers (client_error /
                                      # transport / 429 / 5xx) this long,
                                      # while SOL->USDC still quotes, is
                                      # RETIRED at $0 (pnl = -basis)
        # revival-lane stop (re-look AND second-look entries), GRADUATED
        # 2026-08-12 from the re-look exit A/B (armed 2026-08-04, verdict
        # read 2026-08-11 READABLE-WITH-CAVEATS): arm A died at the tight
        # book stop (40 stop-outs, -$51.67); arm B netted +$4.30 with its
        # wide-stop leg the winner (B-A ~ +$43). Positive number; the
        # trader applies it as -abs(). Every other lane keeps
        # stop_loss_pct.
        "relook_stop_pct": 40,
        # ENDED experiment keys — kept parseable for old configs, read by
        # nothing: arm assignment stopped 2026-08-12 (historical
        # relook_arm stamps on ledger rows remain the record, and an
        # in-flight stamp still rides its close row) and the arm-B 4h
        # time-box died with the experiment (6 fires, all second-look,
        # net -$0.85).
        "relook_ab": False,
        "relook_b_stop_pct": 40,
        "relook_b_maxhold_h": 4,
        # THE TWO-CONTRACT EXIT SYSTEM — paper A/B (2026-08-05; basis:
        # mooner-filter-study treatments, third-strike backtest's
        # strength-condition law, cate-xsignals-ladder autopsy, relook
        # fault split). Every position starts NORMAL (today's exits,
        # bit-identical). Live during hold: mooner FULL score >=
        # whale_min_score AND price above our booked entry -> the position
        # QUALIFIES; deterministic mint-hash 50/50 deals arm W (whale
        # contract: leader-exit/leader-sold take HALF unless the leader
        # grades 💎; stop floor ratchets to entry once 2x printed; after
        # both banking rungs the remainder trails whale_trail_pct) or arm
        # C (control: qualifies, stamped, stays normal). Demotion is
        # instant on a score reading below the bar or price at/below
        # entry; rug-class + route-stop exits always close full in both
        # contracts. False = off/legacy (deploy true; verdict 2026-08-18,
        # aligned with the pre-registered mooner re-run).
        # ENDED 2026-09-25: whale-ab ruled "no W advantage" — load() pins
        # whale_contract and whale_b_key False whatever config.yaml says.
        "whale_contract": False,
        "whale_min_score": 4,        # mooner FULL bar: score 4 = 36.5%
                                     # >=5x on 9,708 outcome mints
        "whale_trail_pct": 55,       # post-rungs remainder trail — the
                                     # strength-conditioned patience; the
                                     # blanket wide trails the studies
                                     # killed never had this gate
        # THE B-KEY (2026-08-05, b-key-design study): a SECOND promotion
        # condition for BIG coins met mid-run. The mooner >=4 key has a
        # structural score-3 ceiling on the $1M+ runner class (band is
        # anti-big by construction, xfirst 0% there — Doom/CATE/旺旺 never
        # armed). B lights during a hold at mcap >= $150k when the live
        # tape shows whale net-buying (whale_net_sol >= whale_b_min AND
        # large_buyers >= 2 — the whale-fomo bars) OR holder growth
        # (>= +25% AND >= +100 holders over the trailing 1.5-3h).
        # Measured on the 152-coin class + 45 mid-cap non-runner controls:
        # lights on 20/44 traded runners (45%) at median 2.58x still ahead
        # (13/20 confirmed >=1.5x next legs; Doom lit at $371k with 21x
        # ahead, CATE at $649k with 127x); control false-positives 5/45
        # (11%); ~2.9 promotions/day. Same contract, same A/B arms, same
        # demotion law (B-reading fades or price <= entry); positions,
        # close/bag rows and marks stamp which key opened the door
        # ("a"|"b"). False = A-key only (deploy true; same 08-18 verdict).
        "whale_b_key": False,
        "whale_b_min": 8.0,          # whale-tape net-SOL bar (>=5 and >=8
                                     # read identically on the class:
                                     # 17/44 lit, 11/17 legs, ctrl 2/45)
        # slow-copy overrides: a day-scale thesis dies by leader exit, rug
        # reflex, stop or wide trail — never by the 6h scalper clock
        "slow_max_hold_h": 72,
        "slow_trail_pct": 45,
        "momentum_fade_exit": True,
        # golden entries (convergence) are exempt from the twitchy fade: a
        # correct convergence entry on SOLdiers faded out at -2% eight min in,
        # then the coin tripled (brain the day before, same shape). Proven
        # multi-wallet evidence overrides the launch-coin distribution cutter;
        # they still exit via banking/breakeven/trail/blow-off/stop/safety.
        "fade_exempt_convergence": False,   # deploy true
        "momentum_fade_max_age_h": 24,  # fade only coins younger than this:
                                        # it is a launch-coin distribution
                                        # cutter; an $18M 140-day coin's chop
                                        # is not "momentum died" (TripleT x17)
        "fade_churn_max_losses": 3,     # N losing fades on one mint in 24h ->
                                        # experiment lanes stop entering it
                                        # for 24h (proven-wallet lanes exempt)
        # post-rug re-buy ban: a mint that exited via a RUG-CLASS reason
        # (trader.RUG_EXIT_REASONS) may not be re-bought by ANY lane —
        # including the pile-in override — for this many hours after the
        # close. GE 2026-07-28: liquidity-rug exit, convergence re-bought
        # 6 min later, -$18.96. Ledger backtest 07-01..07-29: 7 re-entries
        # within 2h of a rug-class close, net -$8.27 (24h window: 10 for
        # -$17.64). 0 = off/legacy (deploy 2.0).
        "rug_reentry_ban_h": 0,
        "momentum_fade_grace_min": 3,  # no momentum-fade before this hold age:
                                       # the entry haircut makes pnl<0 at t=0,
                                       # so a sell-heavy tape closed positions
                                       # 1s after open (2 haircuts for nothing)
        "conviction": True,            # graduated conviction-engine exits
        "follow_leader_sell": "soft",  # soft: feeds conviction · hard: instant
                                       # full exit · off: ignore the leader
        # leader-keep (promoted from the ghost 2026-07-14, user approved): the
        # max-hold CLOCK on a copy of a 💎-hands leader is suppressed while the
        # leader observably still holds (feed-tracked). We leave when THEY sell
        # >=50% (reason "leader-exit"); every JUDGMENT exit stays armed. Never
        # holds blind: an unobservable / non-diamond / non-copy leader keeps
        # the clock.
        "leader_keep": False,
        "dead_after_min": 10,       # no price/route this long -> write it off as a loss
        # ROUTE STOP (deploy true): the price stop is the last to know —
        # 31% of stop-outs fired already past -35% because liquidity dies
        # before price prints. This quotes the real exit for the whole stack
        # and leaves when the realizable price falls away from the mark.
        # The price stop stays armed as the backstop; this only ever leaves
        # EARLIER. A Jupiter outage is never an exit (control probe, same as
        # the reaper). dead-token is the terminal case of the same disease.
        "route_stop": False,
        "route_check_interval_s": 60,     # per position; one quote per check.
                                          # 0 = every ladder call (a tick can
                                          # fire every ~2s per position — that
                                          # is a Jupiter rate-limit risk)
        "route_exit_retention_pct": 85.0, # below this = thin (needs confirm)
        "route_hard_retention_pct": 70.0, # below this = leave on first read
        "route_confirm": 2,               # consecutive thin quotes in [hard,soft)
        "route_min_pos_usd": 5.0,         # dust: not worth the quote call
    },
    "alerts": {
        "webhook_url": "",          # optional: Discord webhook or any JSON endpoint
    },
    "discord": {                    # live trade pushes (memehound-discord.service):
                                    # every ledger open/close -> one webhook line,
                                    # plus an active-positions footer + heartbeat
        "webhook_url": "",          # channel -> Integrations -> Webhooks -> copy URL
        "heartbeat_h": 6,           # standalone positions summary cadence (0 = off)
    },
    "launch": {                     # pump.fun second-zero lane (PAPER ONLY)
        "enabled": True,
        "base_sol": 0.03,           # tiny probes; this lane earns trust first
        "max_positions": 2,
        "watch_min": 10,            # how long a launch stays on the bench
        "recheck_min": 0,           # minutes after prune: one radar re-look
                                    # for births that raised real money
                                    # (0 = off; deploy 20)
        "recheck_min_sol_raised": 3.0,
        "min_dev_buy_sol": 0.2,     # dev skin-in-the-game sweet spot
        "max_dev_buy_sol": 5.0,     # above this the dev IS the exit liquidity
        "min_sol_raised": 3.0,      # real interest, not just the dev
        "min_sol_velocity": 1.0,    # SOL/min into the curve
        "max_sol_velocity": 10.0,   # …but not TOO fast: >10 measured 79%
                                    # dead @60m (coordinated fills)
        "regime_min_hit": 0.15,     # lane parks below this 60m hit rate…
        "regime_lookback": 30,      # …measured over its last N scored shadows
        "min_regime_samples": 10,   # no launch probes on tiny warm-up samples
        "tape_max_subs": 45,        # per-mint trade subs (positions first)
        "tape_mb_per_day": 400,     # ~8k credits/day; governor sheds beyond
        "tape_ration": "daily",     # hourly = spread the ration across the day
        "tape_feeds": [],           # extra keyed feeds: [{rpc_url, mb_per_day,
                                    #   max_subs, name, spent_file}]
        "tape_sub_gate": False,     # only tape launches that could matter
        "tape_sub_min_raise": 1.0,  # gate: late bloomers re-enter at this raise
        "tape_when_parked": False,  # don't spend tape subs on parked launches
    },
    "breakers": {
        "max_daily_loss_sol": 0.75,
        "max_consecutive_losses": 4,
        "cooldown_min": 90,
    },
    "birdeye_key": "",              # optional: unlocks the birdeye scout channel
    "gmgn_key": "",                 # optional: passed to gmgn-cli as GMGN_API_KEY
    "gmgn": {
        "enabled": False,            # requires gmgn-cli config --check to pass
        "cli": "gmgn-cli",
        "rate_per_s": 4.0,           # local budget; GMGN docs say 20 but use headroom
        "burst": 8,
        "min_call_interval_s": 0.35,
        # fleet-wide daily WEIGHT ceilings (bot + walletminer combined, read
        # from both gmgn-*-spent.json meters). 0 = off (legacy). The miner
        # yields at its lower bar; the bot refuses only at the day bar and
        # then serves rug verdicts from gmgn_cache instead of hammering.
        "day_weight_ceiling": 0,
        "miner_weight_ceiling": 0,
        # creator-verdict cache: remember every fetched rug_ratio so a GMGN
        # outage still refuses known-dirty creators. Off = today's behavior.
        "rug_cache_enabled": False,
        "rug_cache_ttl_h": 168,
        # AG drain layer of the cache (agbook harvests "Drained: X of Y"
        # creator history from the paid feed): gap-fill second opinion,
        # served only when both gmgn layers miss and only above THIS bar
        # with at least min_n known launches. 0.0 = layer off (legacy).
        "ag_drain_bad_frac": 0.0,
        "ag_drain_min_n": 5,
        "market_ttl_s": 300,
        "market_limit": 50,
        "trending_intervals": ["1m", "5m", "1h", "6h", "24h"],
        "filters": ["renounced", "frozen", "not_wash_trading"],
        "signal_groups": [
            {"signal_type": [12]},
            {"signal_type": [6, 7]},
            {"signal_type": [11, 13]},
        ],
        "hot_intervals": ["1h", "24h"],
        "hot_limit": 50,
        "hot_filters": ["renounced", "frozen", "not_wash_trading"],
        "trenches_types": ["new_creation", "near_completion", "completed"],
        "trenches_preset": "safe",
        "trenches_limit": 50,
        "track_enabled": True,
        "track_ttl_s": 60,
        "track_limit": 100,
        "track_min_usd": 100,
        "deep_enabled": True,
        "deep_max_per_scan": 2,
        "deep_ttl_s": 600,
        "holders_enabled": False,
        "holders_limit": 20,
        "traders_enabled": False,
        "traders_limit": 20,
        "kline_enabled": True,
        "kline_resolution": "1m",
        "kline_lookback_s": 3600,
    },
    "dune": {                       # weekly wallet pull off the owner's public
                                    # Dune query (couldbebasic "Top Traders
                                    # Query"). Key empty = tool refuses to run;
                                    # the bot itself never calls Dune.
        "api_key": "",
        "query_id": 5263787,        # dune.com/couldbebasic/top-traders
        "finder_query_id": 4824738, # couldbebasic/who-copy-trades (recorded
                                    # for later — nothing calls it yet)
        "max_result_age_h": 24,     # older cached result -> pay for a fresh run
        "min_wallets": 20,          # smaller pull = refused (bad run, not data)
        "poll_timeout_s": 1800,     # whole-chain scan: first live run blew a
                                    # 600s cap; a timed-out execution still
                                    # completes upstream and the NEXT pull
                                    # takes it via the free cached path
    },
    "pumpportal_key": "",           # optional: keyed data connection now;
                                    # Lightning execution option for live probes
    "pumpportal": {                 # extra subs on the ONE allowed socket
        "migrations": False,        # free subscribeMigration (redundant ear)
        "account_trades": False,    # tracked-wallet trade mirror (needs key +
                                    # >=0.02 SOL linked wallet; refusal is
                                    # handled, not fatal)
        "trade_events_per_day": 20000,  # event cap: bonding-curve trades are
                                    # free, PumpSwap 0.01 SOL/10k events —
                                    # 20k/day caps worst case at 0.02 SOL
        "roster_sync_s": 60,        # reconcile subs to the tracker roster
    },
    "recovery": {               # category 1D stream-gap recovery. Gap
                                # RECORDING (data/feed-gaps.json) is always
                                # on; every recovery LANE below is its own
                                # default-off flag with its own persisted
                                # day governor, so rollback is one flag.
                                # Rollout order (plan 2026-08-28, one lane
                                # per 24h of paper observation): cursors ->
                                # wallet catch-up -> tape migration -> pump
                                # reconciliation -> held-pool refresh ->
                                # tape backfill. Abort a lane on duplicate
                                # events, priority-lane delay, cursor
                                # regression, unbounded backlog or an
                                # unexplained RPC increase.
        "wallet_cursor_persist": False,  # durable poll cursors: restarts
                                # replay the downtime span exactly
                                # (data/wallet-cursors.json)
        "wallet_seen_persist_n": 64,  # K5 (2026-09-10): with the cursors,
                                # keep the last N processed signatures per
                                # wallet beside its cursor so a restart's
                                # replay never re-emits what the previous
                                # process already emitted (the seen-set was
                                # RAM only). 0 = off (cursor only).
                                # P4: sized to the WS burst bound (12/60s
                                # x the 180s poll pace = 36; 32 left 8
                                # duplicates after 40 pushes); must be 0
                                # or >= the 25-row poll page
        "spill_max_rows": 5000,      # P5 (2026-09-10): rows the durable
                                # gap-recovery spill (data/discovery-
                                # spill.jsonl) holds before refusing —
                                # a refusal is the reconciler's audited
                                # loss, never a silent displacement
        "wallet_reconnect_catchup": False,  # wallets behind a WS gap ride
                                # the front of the next poll slices
        "wallet_catchup_max": 25,        # urgent wallets per gap
        "wallet_reconnect_catchup_max_per_epoch": 25,  # 2026-09-09: at most
                                # this many catch-up wallets per poll slice
                                # (several gaps — primary + mirror legs each
                                # report one — can queue more than one gap's
                                # cap); the slice budget is unchanged, the
                                # rotation keeps the rest of the slice
        "wallet_max_gap_age_s": 21600,   # older wallet spans are marked
                                # irrecoverable, never blindly replayed
        "tape_migration": False,         # critical tape subs leave a dead
                                # shard for a connected one (sticky)
        "tape_backfill": False,          # bounded critical-mint tape replay
        "tape_rpc_per_day": 1500,        # data/recovery-tape-spent.json
        "tape_max_mints": 12,            # critical snapshot cap per gap
        "tape_max_gap_age_s": 900,
        "pump_reconcile": False,         # outage-only Pump birth/migration
                                # replay -> pumpportal-backfill:* claims
        "pump_rpc_per_day": 1500,        # data/recovery-pump-spent.json
        "pump_max_events": 40,           # decoded nominations per gap
        "pump_max_gap_age_s": 900,
        "max_pages_per_gap": 3,          # signature pages per walk
        "held_pool_refresh": False,      # held positions + subscribed fast
                                # bags re-mark right after a pool gap
    },
    "discovery": {              # category 1E discovery capacity & fairness.
                                # The selector sits ABOVE the durable inbox
                                # and decides WHO is served next — never
                                # what gates apply after. Lane truth lands
                                # in data/discovery-fairness.json every
                                # scan (shadow projections included), so
                                # 24h of comparison exists BEFORE anyone
                                # flips the one flag below. No setting
                                # here can increase provider calls: the
                                # first deployment only redistributes the
                                # existing pair batch and the existing
                                # enrich_top_n seats.
        "fairness_enabled": False,  # scheduler/seats/admission
                                # enforcement flag; rollback is this one
                                # flag back to false
        "strategy_dedupe": False,   # once-per-changed-observation
                                # strategy evaluation — ITS OWN flag, so
                                # the scheduler can arm without it
                                # (validator F1: arm only after the
                                # fingerprint's field list is trusted)
        "pair_batch": 400,          # mints served pair resolution per scan
                                # under enforcement (>= any normal found
                                # set; a flood defers, never drops)
        "retry_after_s": 90,        # a claim unacked this long is a retry
        "weights": {                # deficit round-robin shares (plan
                                # 4/4/3/3/1/1); 0 disables a lane.
                                # CAUTION: held-or-wallet sits ABOVE the
                                # promotion ladder — zero it and held
                                # pair rows starve with NO ladder
                                # rescue; leave it weighted (validator
                                # W6)
            "held-or-wallet": 4,
            "fresh-event": 4,
            "social-curated": 3,
            "retry": 3,
            "reexamine": 1,
            "background": 1,
        },
        "promote_after_s": {        # age promotion: one lane up per
                                # crossed threshold, capped below
                                # held/wallet authority; 0 stops a rung
            "background": 600,
            "reexamine": 480,
            "retry": 360,
            "social-curated": 300,
        },
        "source_claim_max": 500,    # per-source claim slots (fomo-flood
                                # door: one feed can never fill the inbox)
        "durable_reserve": 500,     # claim slots list rows may not enter
        "reconstructible_reserve": 250,  # shed floor: durables stop
                                # displacing list rows at this count
        "pulse_slack_scans": 10,    # service-bound slack for the pulse's
                                # starvation warning (telemetry only)
        # ---- category 1B port (2026-08-29): three staged flags, all
        # default false. Flag-off behavior is current main exactly.
        # Arming order is enforced at load: the per-source schedules and
        # the wake owner both require the inbox swap under them.
        "inbox_enabled": False,     # stage 1 — DiscoveryWorkStore replaces
                                # the legacy claim registry (same file,
                                # schema v2, lossless migration including
                                # FIX-5 parked claims)
        "source_aware_enabled": False,  # stage 2 — collection runs on the
                                # per-source clocks below instead of
                                # polling every provider every scan
        "wake_enabled": False,      # stage 3 — the serialized owner loop:
                                # pending durable work wakes a bounded
                                # incremental epoch within
                                # incremental_wake_s
        "source_intervals_s": {     # owner-approved 1B cadences; consulted
                                # ONLY when source_aware_enabled is true
            "event-drains": 5.0,
            "gecko-lists": 30.0,
            "dex-lists": 60.0,
            "gmgn-flow": 60.0,
            "gmgn-market": 300.0,
            "full-reexamine": 45.0,
        },
        "incremental_batch_mints": 20,  # due-inbox mints per wake epoch
        "incremental_wake_s": 5,    # the <=5s pending-work wake bound
        "retry_base_s": 5,          # inbox/source retry backoff bounds
        "retry_cap_s": 300,
        "work_limit": 5000,         # durable inbox ceiling (= the legacy
                                # DISCOVERY_CLAIM_MAX)
        # ---- second resolver (2026-09-01): DexScreener is the inbox's
        # only resolver and never answers for foreign launchpad births
        # (85 pending / 384 lost measured). Default off = today exactly.
        "second_resolver_enabled": False,  # requires inbox_enabled
        "second_resolver_per_epoch": 5,    # GeckoTerminal token->pools
                                # lookups per incremental epoch, oldest
                                # nomination first (0.45 rps host pacer)
        "second_resolver_per_min": 2,      # rate-aware (2026-09-01 21:47
                                # arming starved gecko-lists): resolver
                                # calls per sliding minute, RAM bucket;
                                # measured Gecko tolerance ~4-5 calls/min
                                # for the WHOLE host, lists+tape included
        "second_resolver_after_attempts": 2,  # Dex empty-market-row
                                # failures before Gecko is asked
        "second_resolver_max_tries": 3,    # Gecko misses per claim before
                                # it is left to the ordinary defer/expire
        # ---- stale-pair refresh (2026-09-01): a gmgn/v2-only token is
        # Dex-re-resolved only when its 300s/45s clock fires while the
        # radar TTL is 180s (1,264 mints/day flip stale, p50 220s).
        "refresh_stale_pairs": False,      # requires inbox_enabled
        "refresh_stale_per_epoch": 20,     # trusted pairs re-resolved per
                                # incremental epoch, oldest first; the Dex
                                # batch path packs 20 mints per request
    },
    # ---- category 2 worker spine (2026-08-31): staged flags, all default
    # false. Flag-off behavior is current main exactly. Arming order is
    # enforced at load: the offload seam requires the runtime under it.
    "category2": {
        "enabled": False,           # stage 1 — Category2Runtime worker +
                                # bounded priority set + category2-health.json
        "enrichment_offloaded": False,  # stage 2 — scan() hands the enrich
                                # block to the runtime instead of awaiting
                                # it on the discovery clock (2C seam)
        "fomo_evidence": False,     # phase C (2D) — the runtime's attach
                                # loop reads the fomo sidecars' LOCAL files
                                # (data/fomo-discovery.sqlite +
                                # data/fomo-latest.json; the daemon never
                                # touches Fomo auth) and submits
                                # evidence-only observations for mints the
                                # scanner already tracks — fomo-only mints
                                # are counted, never created or nominated
        "evidence_shadow": False,   # phase D (2G SHADOW) — after each
                                # completed scan the runtime assembles one
                                # EvidenceRecord per ranked token BESIDE
                                # the old path (staged cutover, build-order
                                # counterweight #5). Consumed by NOTHING:
                                # category 3 wiring (evidence_serving) is a
                                # later phase, after live soak.
        "evidence_shadow_max_bytes": 4_000_000,  # artifact byte cap; disk
                                # exposure bounded at (rotations+1)x —
                                # two disk crises this summer, the cap is law
        "evidence_shadow_rotations": 12,  # rotated generations kept
                                # (.1 .. .12): 13 x 4 MB = 52 MB, ~22 min
                                # of trace at the live ~2 records/s
                                # (round-2 repair 2026-09-09; was 1).
                                # Floored at 4 in the runtime (cold
                                # review 2026-09-10)
        "evidence_shadow_min_minutes": 20,  # the kept window must cover
                                # at least this many minutes (>= 1): the
                                # runtime raises the EFFECTIVE rotations
                                # (never lowers; max 48) when the bytes
                                # written in the last window, the recent-
                                # window rate or the boot-average rate
                                # would keep less (cold review 2026-09-10:
                                # 18 min at 47 KB/s; re-attack S3: 14 min
                                # after a 2.2x spike)
        "class_idle_alert_s": 600,  # an armed producer class idle longer
                                # than this is listed in health's
                                # starved_classes (round 2)
        "fomo_attach_interval_s": 60,   # attach cadence (slow lane)
        "fomo_freshness_s": 300,    # rows older than this never attach
        "opportunity_monitor": False,  # local four-group fast observation;
                                # requires enabled + fomo_evidence, no trades
        "monitor_targets": {"trending": 60, "early": 60,
                            "recovery": 50, "quiet": 30},
        "monitor_interval_s": 1,
        "monitor_roster_interval_s": 15,
        "monitor_min_dwell_s": 600,
        "monitor_early_age_s": 3600,
        "monitor_recovery_keep_s": 21600,
        "monitor_quiet_keep_s": 86400,
        "monitor_fresh_s": 10,
        "monitor_trend_move_pct": 10,
        "monitor_recovery_drawdown_pct": 20,
        "monitor_attention_move_pct": 5,
        "monitor_history_max_bytes": 128_000_000,  # total across two segments
        "queue_bound": 64,          # priority-set bound; positions/pending
                                # (classes 1-2) always admit — sheds start
                                # at the lowest class
        "positions_refresh_per_cycle": 2,   # class-1 producer: held mints
                                # re-enriched per cycle at most this many —
                                # the cap that keeps positions from
                                # monopolizing the queue
        "position_refresh_min_s": 300,      # per-mint producer cooldown
                                # (classes 1/4/5/6 share it): a mint just
                                # refreshed is not refreshed again inside
                                # this window
    },
    # ---- Category 3 part 6 (2026-09-25): the two Fomo taps. Both default
    # SHADOW (the new path writes what it would have done beside the old
    # path); the owner flips each to "live" in config.yaml after the
    # shadow rows and the CAT-1 `fomo-taps` area have shown their numbers.
    "fomo_taps": {
        "marks": "shadow",          # shadow | live — a held position's mark
                                # is the freshest valid one among the
                                # Jupiter 1 Hz quote, the Fomo second-bar
                                # (coin on a Fomo slot) and the Dex/Gecko
                                # record price. shadow: `mark/shadow` rows,
                                # exits still fire on the Jupiter mark.
                                # live: the exit ladder runs on the
                                # freshest mark; the close row names it.
        "nominations": "shadow",    # shadow | live — between the 30 s passes
                                # the radar's inbox takes coins from the
                                # record's live feeds (Fomo lists, GMGN KOL
                                # rows, ear mentions) as they arrive.
                                # shadow: `nomination/shadow` rows with the
                                # lead time over the scan. live: admitted
                                # with the durable claim (requires
                                # discovery.inbox_enabled); the examination
                                # keeps every gate.
        "band_pct": 25.0,           # sanity band: Fomo may win the mark only
                                # within this percent of the last Jupiter
                                # (or record) anchor; outside it the mark
                                # is `mark/fomo-rejected`
        "fomo_max_age_s": 30.0,     # a Fomo bar older than this never
                                # competes for a mark (Jupiter is 1 Hz)
    },
    "fees": {
        "priority_estimate": False, # record Helius getPriorityFeeEstimate
                                    # (recommended) on each paper fill —
                                    # 1 credit/call, 30s cache
        "cache_s": 30,
        "paper_network_fees": False,
        "paper_fee_payer": "",     # public key only; never signs or sends
        "paper_fee_simulate": False,  # OFF: the unsigned-build probe cannot
                                    # succeed (the payer funds neither side)
                                    # and failed 30/30 live. See fees.py.
        "paper_base_fee_lamports": 5_000,
        # Measured 2026-08-11 (see memehound/fees.py for the derivation):
        # p95 of 5,943 Jito landed-tip snapshots = 10,556 lamports; median
        # 3,546. Was 100,000 — ~28x the median, traceable to an uncited
        # 0.0005 SOL figure that appears nowhere in data/.
        "paper_priority_fee_fallback_lamports": 10_000,
    },
    "jupiter_key": "",              # free portal key (https://portal.jup.ag):
                                    # 1 rps vs keyless 0.5 — jup_* calls send
                                    # it as x-api-key on api.jup.ag when set
    "jupiter_key_2": "",            # second portal key: calls shard round-
                                    # robin across both (~2 rps effective,
                                    # each key under its own 1 rps ceiling)
    "jupiter": {
        # Four separate organizations. Secrets belong only in gitignored
        # config.yaml or env; status/log output emits role names, never keys.
        "developer_key": "",
        "free_keys": ["", "", ""],
        "developer_rps": 9.0,       # sustained target below the 10 RPS cap
        "free_rps": 1.0,
        "max_in_flight": 16,          # reserves one trade + one mark slot
        "position_price_interval_s": 1.0,
        "healthy_quote_target_s": 5.0,  # telemetry SLO; rate is below
        "quotes_per_second": 8,
        "candidate_batch_size": 50,
        "dust_batch_size": 50,
    },
    "ghost": {                      # paper-on-paper A/B sidecar (ghost.py)
        "enabled": False,
        "stage_ladder": False,      # 2026-07-24 hybrid A/B: micro entries
                                    # (pool < 25k) ride +150/+300 rungs
        "moonshot_ladder": False,   # winner-study 2026-07-11 exit ladder:
                                    # bank 25% at +50% (50% on blow-off tape),
                                    # trail 50%-wide until 5x, then 30%
        "diamond_bag": False,       # ladder trail-close on a WINNER sells 80%
                                    # and vaults 20% as a diamond bag
        "leader_keep": False,       # 2026-07-14: a CLOCK exit (max-hold) on a
                                    # diamond-hands leader's copy doesn't
                                    # mirror-close while that leader still
                                    # holds — ride until THEY sell (>=50%),
                                    # the ladder trail, or the dead reap
                                    # (vault.py) — the fix for "we sold the
                                    # lot and it ran 2M→100M without us"
    },
    "vault": {                      # diamond-bag book (vault.py). Only exits:
                                    # warden rug reflex + this catastrophic
                                    # floor — a bag whose price (mcap proxy:
                                    # supply fixed once renounced) holds under
        "floor_frac": 0.25,         # floor_frac of its vaulting price for
        "floor_hours": 48,          # floor_hours books dead at market.
                                    # Placeholders — pending mcap study tunes.
    },
    "pulsecheck": {             # external job-liveness watchdog
                                # (pulsecheck.py, memehound-pulse.timer).
                                # 2026-08-17: disk-full killed scan_loop and
                                # the process stayed "active" for 3 days
                                # while every job artifact froze. Thresholds
                                # sized against the writers' cadence:
        "radar_stale_min": 10,      # scanner rewrites radar.json every ~45s
        "state_stale_min": 15,      # trader_state.json saves continuously
        "ledger_quiet_h": 12,       # SOFT warn only: newest close row age
                                    # (a bear market may honestly not trade)
        "restart_cap_min": 60,      # at most one auto-restart per hour;
                                    # capped runs alarm but do not restart
        "soft_alert_cap_h": 6,      # quiet-ledger alert at most once per 6h
        "service": "memehound.service",
                                # Soft HEALTH stage (2026-09-01): the daemon
                                # already writes honest discovery-health.json
                                # and feed-gaps.json but nothing told a
                                # human; GMGN dead 17 days, dune-pull failed
                                # since 08-31, 2,000-restart sidecar storms
                                # and two disk-full kills all went unalerted.
                                # Alert-only, transition-based, never a
                                # restart. Master knob OFF until flipped.
        "health_alerts_enabled": False,
        "health_realert_h": 6,      # re-alert a persisting finding at most
                                    # once per 6h (set change alerts at once)
        "source_fail_n": 3,         # discovery source: consecutive failures
        "source_stale_x": 3,        # ...or last success > 3x its interval
        "source_stale_floor_min": 10,   # never call a source stale under 10m
                                    # (a failing source's next_due is a short
                                    # backoff, not its interval)
        "health_file_stale_min": 30,    # discovery-health.json itself unwritten
        "inbox_oldest_h": 12,       # oldest pending inbox item
        "inbox_pending_frac": 0.8,  # pending >= 0.8 x max_items
        "inbox_lost_delta_alert": 200,  # 2026-09-09: lost_total is monotonic
                                    # (was a standing alert every 5 min);
                                    # alert when more than this many were
                                    # lost inside inbox_lost_window_min, or
                                    # the inbox reports saturated
        "inbox_lost_window_min": 30,
        "clock_skew_s": 60,         # 2026-09-09: a health stamp (file or a
                                    # source's last success/attempt) more
                                    # than this far in the FUTURE is clock
                                    # skew -> alert, never "fresh"
        "wallet_ws_silent_s": 600,  # 2026-09-09: wallet WS connected but no
                                    # frame for this long -> wallet-ws-silent
                                    # alert; the daemon opens a wallet-ws
                                    # gap at the same threshold so the ledger
                                    # and the alert agree (0 = off)
        "disk_min_free_gb": 100,    # free GB on the data/ filesystem
        "memory_max_gb": 6,         # main-pid RSS of each memory_services unit
        "memory_services": ["memehound.service",
                            "memehound-v2-bridge.service"],
        "failed_unit_patterns": ["memehound*", "gmgn*"],   # list-units globs
                                # HARD trading-dead probe (2026-09-21, audit
                                # record A): nine days with the loop alive
                                # (radar/state fresh, unit active) and EVERY
                                # outbound HTTP call dead in the pool; no
                                # HARD probe looked at HTTP success. Reads
                                # the daemon's http block in
                                # discovery-health.json (per-host last
                                # response) — or, for an older daemon, the
                                # market sources' last success — and
                                # restarts (under restart_cap_min) when
                                # nothing answered for trading_dead_min.
                                # Missing/unreadable evidence carries the
                                # previous verdict. Master knob OFF until
                                # flipped: the pulse timer runs this file
                                # live, and arming it against the current
                                # dead daemon restarts it at the next tick.
        "trading_dead_enabled": False,
        "trading_dead_min": 15,
        "trading_dead_sources": ["dex-lists", "gecko-lists"],
        "trading_dead_market_hosts": [   # http block: only these hosts'
            "api.dexscreener.com",       # 2xx count as "market reachable"
            "api.geckoterminal.com",     # (cold attack D1, 2026-09-21)
            "api.jup.ag", "lite-api.jup.ag"],
    },
    "trade_watchdog": {         # run.py trade-watchdog (memehound-trade-
                                # watchdog.service, 15-minute windows).
                                # 2026-09-21: 900 consecutive "no new buys"
                                # windows only appended a notes file. After
                                # dead_windows empty windows in a row it
                                # writes ONE discord-alerts row (TRADING
                                # DEAD), stays quiet, and writes one
                                # TRADING RESUMED row when buys return.
        "dead_windows": 8,          # 8 x 15m = 2h without a buy
    },
    "tape": {                   # the market-cap/price tape sidecar
                                # (mcaptape.py, memehound-tape.service).
                                # 2026-08-17: EYE faded off launch watch at
                                # 0.99 SOL, climbed its curve UNWATCHED for
                                # 84 min, graduated and ran $180k->$1.2M in
                                # its first pool minute — zero price
                                # coverage outside trending slices + open
                                # positions. Discovery phase 1: RECORD
                                # ONLY; nothing reads the tape yet.
        "enabled": False,           # master: the sidecar idles when off
        "jup_polls": False,         # Price V3 batches (50/call, ~60s) over
                                    # fresh graduations + hot tape mints
        "curve_heartbeat": False,   # bonding-curve reads (100/call, ~5 min)
                                    # over pre-pool births; alchemy.batch_url
                                    # only — empty key = heartbeat idle
        "ear_mentions": False,      # jup-poll the coins the ears NAME
                                    # (adapter mentions + ag-alerts):
                                    # <60min = every pass, <24h = every
                                    # 10th, capped 2,000, mention-time
                                    # only; rides the same jup budget
        "jup_day_call_budget": 60_000,    # data/tape-jup-spent.json
        "curve_day_call_budget": 8_000,   # data/tape-curve-spent.json
        "retention_days": 14,       # tape.sqlite prune horizon
    },
    "narrative": {              # narrative digest (narrative_digest.py,
                                # memehound-narrative-digest.timer, opt-in).
                                # 2026-09-05: the X bridge archives ~17k
                                # posts/36h into data/x-permanent and nobody
                                # read them; the coordinator found the whole
                                # meta by hand in 10 minutes. This job
                                # aggregates the last window_h of the archive
                                # per symbol, makes ONE pinned `claude -p`
                                # call, and records the result (data/
                                # narrative/*.md + latest.json + a record-only
                                # Discord card). Off the trading path: nothing
                                # reads its output. OFF until flipped.
        "enabled": False,           # the CLI refuses unless true or --dry-run
        "window_h": 6,              # hours of archive per digest
        "runs_per_day": 4,          # UTC-day budget, counted from
                                    # data/agents/llm-journal.jsonl
        "model": "haiku",           # pinned small model — the same id as
                                    # agents.wave_call_model; never the CLI
                                    # default
        "top_n": 25,                # coins in the packet / the table
    },
    "live_trading": False,
    "tracked_wallets": [],
}


def _merge(base: dict, over: dict) -> dict:
    out = deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


class Section:
    def __init__(self, d: dict):
        self._d = d

    def __getattr__(self, k):
        try:
            v = self._d[k]
        except KeyError:
            raise AttributeError(k) from None
        return Section(v) if isinstance(v, dict) else v

    def as_dict(self):
        return self._d


_WALLET_SEEN_MIN = 25       # tracker.POLL_SIGNATURE_PAGE (not imported:
                            # config must stay dependency-free)

# category2.evidence_shadow_max_bytes floor (record Y #9). The runtime
# raises the EFFECTIVE rotations up to the cap so the kept window covers
# evidence_shadow_min_minutes; a segment too small for that at the
# reference write rate, or smaller than one record, can never reach the
# floor health prints. Such a value is clamped up at load, logged, and
# noted on the section. The cap mirrors evidence_shadow.MAX_SHADOW_ROTATIONS
# (not imported: config must stay dependency-free; pinned by a test).
EVIDENCE_SHADOW_MAX_ROTATIONS = 48
EVIDENCE_SHADOW_REFERENCE_RATE_BPS = 50_000   # live 42-52 KB/s (record Y)
EVIDENCE_SHADOW_RECORD_BYTES = 65_536         # one record's upper bound


def _clamp_evidence_shadow_max_bytes(category2_cfg: dict) -> None:
    """Record Y #9: the segment must let the rotation cap keep the floor
    at the reference rate, and must hold one record; smaller is clamped
    up, logged and noted (never refused: the floor is the promise)."""
    max_bytes = category2_cfg["evidence_shadow_max_bytes"]
    minutes = float(category2_cfg["evidence_shadow_min_minutes"])
    floor = max(EVIDENCE_SHADOW_RECORD_BYTES, math.ceil(
        EVIDENCE_SHADOW_REFERENCE_RATE_BPS * 60.0 * minutes
        / EVIDENCE_SHADOW_MAX_ROTATIONS))
    if max_bytes >= floor:
        return
    note = (f"category2.evidence_shadow_max_bytes {max_bytes} clamped to "
            f"{floor}: {EVIDENCE_SHADOW_MAX_ROTATIONS} x {max_bytes} B "
            f"cannot keep {minutes:g} min at "
            f"{EVIDENCE_SHADOW_REFERENCE_RATE_BPS} B/s, or one record "
            f"({EVIDENCE_SHADOW_RECORD_BYTES} B)")
    category2_cfg["evidence_shadow_max_bytes"] = floor
    category2_cfg["evidence_shadow_max_bytes_note"] = note
    logging.getLogger("memehound.config").warning(note)


def _validate_recovery(recovery_cfg: dict) -> None:
    """P4/P5 (2026-09-10): the seen window is 0 (off) or at least one
    poll page — a window smaller than a page cannot dedupe the page
    that replays it; the spill bound is a positive integer."""
    n = recovery_cfg.get("wallet_seen_persist_n")
    if isinstance(n, bool) or not isinstance(n, int) or n < 0 \
            or (0 < n < _WALLET_SEEN_MIN):
        raise ValueError(
            "recovery.wallet_seen_persist_n must be 0 (off) or an integer "
            f">= {_WALLET_SEEN_MIN} (the poll page size)")
    rows = recovery_cfg.get("spill_max_rows")
    if isinstance(rows, bool) or not isinstance(rows, int) or rows < 1:
        raise ValueError("recovery.spill_max_rows must be a positive integer")


# ENDED experiments (Category 3 part 0, owner 2026-09-23: "switched off,
# not managed"). These keys stay parseable so an old config.yaml still
# loads, but load() discards whatever the file says and pins the off value
# — no config.yaml key re-arms whale-ab, grader-cohort or x-first. Their
# rulings live in memehound/experiments.py (GRAVEYARD) and
# research/cat3/part0-experiments-final.md. Re-running one is a code change.
ENDED_EXPERIMENT_KEYS = (
    ("exits", "whale_contract", False),      # whale-ab: the two-contract exit A/B
    ("exits", "whale_b_key", False),         # whale-ab: its B-key promotion door
    ("scout", "cohort_tagging", False),      # grader-cohort: plan|incumbent stamps
    ("mooner", "x_first_per_day", 0),        # x-first: forced looks per day
)


def load(path: str = "config.yaml") -> Section:
    user = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            user = yaml.safe_load(f) or {}
    cfg = _merge(DEFAULTS, user)
    for section, key, off in ENDED_EXPERIMENT_KEYS:
        cfg.setdefault(section, {})[key] = off
    # category 1B port: staged discovery flags must be booleans, and the
    # later stages cannot arm without the inbox swap under them — a config
    # that asks for schedules or wakes over the legacy registry is a
    # contradiction, refused loudly at load rather than half-honored.
    discovery_cfg = cfg["discovery"]
    for flag in ("inbox_enabled", "source_aware_enabled", "wake_enabled",
                 "second_resolver_enabled", "refresh_stale_pairs"):
        if type(discovery_cfg.get(flag)) is not bool:
            raise ValueError(f"discovery.{flag} must be boolean")
    if ((discovery_cfg["source_aware_enabled"]
            or discovery_cfg["wake_enabled"])
            and not discovery_cfg["inbox_enabled"]):
        raise ValueError(
            "discovery.source_aware_enabled and discovery.wake_enabled "
            "require discovery.inbox_enabled (the 1B port arms in stages)")
    # the second resolver and the stale-pair refresh both live in the
    # inbox's incremental epoch: without the inbox they would be armed
    # over nothing — refused loudly, like the ladder above
    for flag in ("second_resolver_enabled", "refresh_stale_pairs"):
        if discovery_cfg[flag] and not discovery_cfg["inbox_enabled"]:
            raise ValueError(
                f"discovery.{flag} requires discovery.inbox_enabled")
    # category 2 spine: the offload seam without the runtime under it is a
    # contradiction (enrichment would be submitted to nothing) — refused
    # loudly at load, mirroring the discovery ladder above.
    category2_cfg = cfg["category2"]
    for flag in ("enabled", "enrichment_offloaded", "fomo_evidence",
                 "evidence_shadow", "opportunity_monitor"):
        if type(category2_cfg.get(flag)) is not bool:
            raise ValueError(f"category2.{flag} must be boolean")
    for key in ("evidence_shadow_rotations", "class_idle_alert_s",
                "evidence_shadow_min_minutes", "evidence_shadow_max_bytes"):
        value = category2_cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not value > 0 or value != value or value == float("inf"):
            raise ValueError(f"category2.{key} must be positive and finite")
    # cold re-attack 2026-09-10 (S3): a floor under one minute is no floor
    if category2_cfg["evidence_shadow_min_minutes"] < 1:
        raise ValueError("category2.evidence_shadow_min_minutes must be >= 1")
    _clamp_evidence_shadow_max_bytes(category2_cfg)
    if category2_cfg["enrichment_offloaded"] and not category2_cfg["enabled"]:
        raise ValueError(
            "category2.enrichment_offloaded requires category2.enabled "
            "(the category 2 runtime arms in stages)")
    if category2_cfg["fomo_evidence"] and not category2_cfg["enabled"]:
        raise ValueError(
            "category2.fomo_evidence requires category2.enabled "
            "(the category 2 runtime arms in stages)")
    if category2_cfg["evidence_shadow"] and not category2_cfg["enabled"]:
        raise ValueError(
            "category2.evidence_shadow requires category2.enabled "
            "(the category 2 runtime arms in stages)")
    if category2_cfg["opportunity_monitor"]:
        if not (category2_cfg["enabled"] and category2_cfg["fomo_evidence"]):
            raise ValueError("category2.opportunity_monitor requires enabled and fomo_evidence")
        targets = category2_cfg["monitor_targets"]
        if (not isinstance(targets, dict)
                or set(targets) != {"trending", "early", "recovery", "quiet"}
                or any(type(n) is not int or n < 0 for n in targets.values())
                or sum(targets.values()) != 200):
            raise ValueError("category2.monitor_targets must allocate exactly 200 seats")
        for key in ("monitor_interval_s", "monitor_roster_interval_s",
                    "monitor_min_dwell_s", "monitor_early_age_s",
                    "monitor_recovery_keep_s", "monitor_quiet_keep_s",
                    "monitor_fresh_s", "monitor_trend_move_pct",
                    "monitor_recovery_drawdown_pct", "monitor_attention_move_pct"):
            value = category2_cfg[key]
            if (type(value) not in (int, float) or not math.isfinite(value)
                    or value <= 0):
                raise ValueError(f"category2.{key} must be positive and finite")
        if (not .2 <= category2_cfg["monitor_interval_s"] <= 10
                or not 1 <= category2_cfg["monitor_roster_interval_s"] <= 60
                or category2_cfg["monitor_recovery_drawdown_pct"] >= 100):
            raise ValueError("category2 monitor cadence or drawdown outside bounds")
        size = category2_cfg["monitor_history_max_bytes"]
        if type(size) is not int or not 8192 <= size <= 1_000_000_000:
            raise ValueError("category2.monitor_history_max_bytes must be 8192..1000000000")
    # Category 3 part 6: the two Fomo taps arm by name, shadow or live,
    # nothing else; live nominations need the inbox they nominate into
    taps_cfg = cfg["fomo_taps"]
    for knob in ("marks", "nominations"):
        if taps_cfg.get(knob) not in ("shadow", "live"):
            raise ValueError(f"fomo_taps.{knob} must be 'shadow' or 'live'")
    if taps_cfg["nominations"] == "live" and not discovery_cfg["inbox_enabled"]:
        raise ValueError("fomo_taps.nominations live requires "
                         "discovery.inbox_enabled")
    for key, upper in (("band_pct", 100.0), ("fomo_max_age_s", 3600.0)):
        value = taps_cfg.get(key)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not 0 < value <= upper):
            raise ValueError(f"fomo_taps.{key} must be in (0, {upper:g}]")
    # env overrides
    if os.environ.get("MEMEHOUND_RPC_URL"):
        cfg["rpc_url"] = os.environ["MEMEHOUND_RPC_URL"]
    elif os.environ.get("MEMEHOUND_HELIUS_KEY"):
        cfg["rpc_url"] = ("https://mainnet.helius-rpc.com/?api-key="
                          + os.environ["MEMEHOUND_HELIUS_KEY"])
    if os.environ.get("MEMEHOUND_GRADE_RPC_URL"):
        cfg["grade"]["rpc_url"] = os.environ["MEMEHOUND_GRADE_RPC_URL"]
    if os.environ.get("MEMEHOUND_WEBHOOK"):
        cfg["alerts"]["webhook_url"] = os.environ["MEMEHOUND_WEBHOOK"]
    if os.environ.get("MEMEHOUND_BIRDEYE_KEY"):
        cfg["birdeye_key"] = os.environ["MEMEHOUND_BIRDEYE_KEY"]
    if os.environ.get("MEMEHOUND_GMGN_KEY"):
        cfg["gmgn_key"] = os.environ["MEMEHOUND_GMGN_KEY"]
    elif os.environ.get("GMGN_API_KEY"):
        cfg["gmgn_key"] = os.environ["GMGN_API_KEY"]
    if os.environ.get("MEMEHOUND_JUPITER_KEY"):
        cfg["jupiter_key"] = os.environ["MEMEHOUND_JUPITER_KEY"]
    if os.environ.get("MEMEHOUND_JUPITER_KEY_2"):
        cfg["jupiter_key_2"] = os.environ["MEMEHOUND_JUPITER_KEY_2"]
    if os.environ.get("MEMEHOUND_JUPITER_DEVELOPER_KEY"):
        cfg["jupiter"]["developer_key"] = os.environ[
            "MEMEHOUND_JUPITER_DEVELOPER_KEY"]
    free_keys = list(cfg["jupiter"].get("free_keys") or [])[:3]
    free_keys += [""] * (3 - len(free_keys))
    for i in range(1, 4):
        value = os.environ.get(f"MEMEHOUND_JUPITER_FREE_KEY_{i}")
        if value:
            free_keys[i - 1] = value
    cfg["jupiter"]["free_keys"] = free_keys
    role_keys = [str(cfg["jupiter"].get("developer_key") or ""),
                 *(str(value or "") for value in free_keys)]
    if any(role_keys) and not all(role_keys):
        raise ValueError(
            "Jupiter role mode requires all four organization credentials")
    if len([key for key in role_keys if key]) != len(
            {key for key in role_keys if key}):
        raise ValueError("Jupiter role credentials must be unique")
    if any(role_keys) and int(cfg["jupiter"].get("max_in_flight", 16)) < 3:
        raise ValueError(
            "Jupiter role mode requires max_in_flight of at least 3")
    if os.environ.get("MEMEHOUND_DUNE_KEY"):
        cfg["dune"]["api_key"] = os.environ["MEMEHOUND_DUNE_KEY"]
    _validate_recovery(cfg["recovery"])
    return Section(cfg)
