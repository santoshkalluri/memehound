# Experiment review — 2026-07-07

The (a)–(g) review the 2026-07-03 feature freeze was waiting for. Read-only
analysis over `launches.jsonl` (107,678 labeled launches, ~4 days:
97,899 faded / 9,723 rugged / 49 graduated), the shadow ledger (current
1,000-mark window), `run.py report`, and watch.log meters (33h window —
the log rotates at 10MB).

Method note: base rates here are per-launch outcome shares; "hit60" is
price > entry at 60 minutes on shadow marks. Small-n rows are labeled.

## (a) Scout channels — import dominates, hot-pair is dead

| channel | passed | rate |
|---|---|---|
| import (Dune etc.) | 85/273 | **31.1%** |
| gmgn-kol | 5/72 | 6.9% |
| gmgn-smartmoney | 10/209 | 4.8% |
| launchwin | 1/11 | 9.1% (n tiny) |
| position | 0/20 | 0% |
| birdeye | 0/6 | 0% |
| winner | 1/879 | 0.1% |
| hot-pair | 0/1057 | **0% — retire** |

Verdict: external-dashboard nomination + own chain grading beats every
on-chain discovery channel by an order of magnitude. hot-pair has now
failed 1,057 consecutive grades; its budget belongs to import/gmgn-kol.

## (b) Mayhem vs organic — assumption INVERTED

| cohort | n | graduated | rugged |
|---|---|---|---|
| mayhem | 30,966 | 0.09% | **2.6%** |
| organic | 76,712 | 0.03% | **11.6%** |

Mayhem-mode launches graduate at 3× the organic rate and rug 4.5× less.
"Mayhem pollution" was the wrong frame — the cohort is *safer* than
organic pump.fun launches. Any scoring penalty on `mayhem` should be
removed; if anything it is a mild positive prior.

## (c) Smart buyers on launch — a RESOLUTION signal, not a quality signal

Within tape-observed launches only (buyers>0, n=5,348 — removes the
"unobserved launches can't show smart buyers" bias):

| cohort | n | graduated | rugged |
|---|---|---|---|
| smart=0 | 5,267 | 0.09% | 11.5% |
| smart>0 | 81 | **2.47%** | **46.9%** |

Tiered smart wallets buying a launch means the launch resolves
*decisively*: 27× the graduation rate AND 4× the rug rate. They are
informed — but half the time the information is "we are the exit
liquidity operation." As an entry signal it loses (launch-smart shadow
lane: 6% hit60, median x0.55, n=16). Verdict: park launch-smart paper
entries; keep the 🧲 as a recorded resolution flag and keep the
insider/dev-sell veto half, which is doing its job.

## (d) Name waves — mild, keep recording

first-of-name: 11.5% rug · wave 2–5: 8.8% rug, best grad share (0.08%) ·
wave 5+: 4.7% rug, lowest grad. Late-wave copies are safer but sleepier;
early-wave (2–5) is the interesting pocket. No tradable edge at current
n — stays a recorded feature.

## (e) Velocity ceiling — re-validated, and the sweet spot is 2–5

Shadow launch marks, scored n=627:

| SOL/min | n | median 60m | dead (<0.5x) |
|---|---|---|---|
| 0–2 | 61 | x0.82 | 10% |
| 2–5 | 214 | x0.77 | **2%** |
| 5–10 | 136 | x0.54 | 37% |
| 10–20 | 150 | x0.36 | 77% |
| 20+ | 66 | x0.19 | 92% |

Monotonic death above 5 SOL/min. The 10.0 spend ceiling is validated; the
evidence would support tightening toward ~8.

## (q) The qualifier selects rugs — this is the launch lane's disease

Qualified launches: 58.1% rug vs 6.5% unqualified. Within tape-observed:
**366 qualified → 0 graduated, 55.7% rugged.** The qualifier
(velocity/raise thresholds) is adversarially selected — manufactured
pumps are built to pass exactly those thresholds. This is *why* the lane
regime-parks. A qualifier rebuild (organic-shape gate: tape breadth +
velocity ceiling + taint as pre-conditions, not post-checks) is the
single highest-leverage launch-lane change, post-freeze.

## Copy-lane guards — validated

copy-taken 39% hit60 / median x0.94 vs copy-skipped 19% / x0.47: the
slip+chase guards are skipping genuinely worse entries (+20pt spread).
copy-muted at 52% (n=31) hints the auto-mute may clip some good leaders —
revisit at n≥100. convergence is weak (14%, n=14).

## (f)(g) Budgets — inside the fence

Tape: ~1.2 GB/day metered (governor sheds past the 800 MB config; critical
subs keep streaming through shed). Projection ~0.72M credits/mo on key #2 —
inside its 1M free tier. PumpPortal creates: ~1 MB/h, free. Wallet-feed
HTTP on key #1 unchanged. No credit emergency.

## P&L context

Realized $-88.73 lifetime on 200 closes, 33% wr; total P&L $-79.21 with
open positions. Not profit — but the trend vector is the scoreboard's job
(capture/participation/giveback lands in tomorrow's autopsy).

## The F1 decision ($49 Helius + 0.3 SOL live probe)

**Hold, one more week.** No lane shows positive expectancy yet, so live
money hasn't been earned under the agreed gate. What the evidence DOES
support now, as config-level moves within the freeze's spirit:

1. Retire hot-pair scout budget → reallocate to import + gmgn-kol.
2. Park launch-smart paper entries; keep insider/dev-sell vetoes.
3. Remove any mayhem penalty in scoring (it's backwards).
4. Post-freeze build queue, in evidence order: qualifier rebuild (q),
   then copy-mute hysteresis re-tune at higher n.

Re-run this review when the giveback/participation scoreboard has ~5 days
of rows; if the copy lane's guard-adjusted expectancy turns positive,
that's the lane that earned the probe.

## Caveats

Shadow ledger is a rolling 1,000-mark window (~1 day at current volume) —
velocity/kind cuts reflect recent regime, not the full 4 days. Meter
window is 33h. smart>0 n=81 and copy-muted n=31 are small. Mayhem cohort
may differ structurally (platform-boosted), so "remove penalty" is safe
but "positive prior" needs another week of rows.
