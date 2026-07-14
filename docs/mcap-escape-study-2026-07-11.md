# Mcap escape-velocity study: does breaking $1M mean "fuel to run more"?

Read-only analysis of `/home/user/f2/memehound` radar data, 2026-07-04 11:24 -> 2026-07-11 06:24 UTC.
Hypothesis under test (user): *"a coin that breaks $1M market cap has fuel to run more — exiting
below that doesn't make sense."*
Scripts in this scratchpad dir: `extract_worker.py` / `extract_live.py` (23.2M mcap sightings,
170,881 mints, from the 6.1 GB gzip archive + live db read-only), `crossings.py` (path rebuild +
threshold crossings), `summarize_crossings.py`, `aj_predictors.py` (competing-risks estimator +
predictors), `ladders_mcap.py` (ladder backtest). Method mirrors the 2026-07-11 winner study
(same spike-filter + median-of-3 denoise, plus two new guards below).

## 0. Headline

**The hypothesis does not survive contact with the well-measured data — and the reason it *looks*
true is itself the most useful finding.** In the naive read, continuation probability climbs with
market cap (53% at 100k -> 77% at 1M -> 83% at 2M): apparent escape velocity. Both artifacts I had
to remove (corrupt-scale prints, then coverage survivorship) inflated exactly that gradient. After
correction, a coin that cleanly crosses $1M is *more* likely to lose half than to double from there
(65% vs 21% by 96h) — the worst ratio of any band except $5M. What *is* true: the median clean
$1M-crosser still overshoots to ~1.7M before topping, so the cross itself is a bad *panic-sell*
point — but it is an even worse *free-roll* point. At the position level, an "exit nothing below
$1M" rule is ruinous (71% of armed entries end red under hold-24h); a narrow "once above $1M, stop
tightening and exit only if the level fails" tweak is at best noise-level positive (n=9 paths).

## 1. Universe and sample sizes

| set | n |
|---|---|
| mints with any mcap sighting | 170,881 |
| sightings extracted (archive + live db) | 23.2M |
| universe: >=10 sightings over >=20 min | 18,203 mints |
| clean from-below crossings recorded (all 6 thresholds) | 2,745 |
| of which decision-point-clean (crossed observed at <=1.5T, prior print <=30 min before) | 731 at 100k ... 224 at 1M |

Two data-quality guards were **required** (both discovered mid-study, both inflating the
hypothesis if skipped):

1. **Corrupt-scale prints.** 11.4% of all sightings carry mcap ~10^4x the token's liquidity
   (billions of $ on a 175k book) — a bad supply/price scale from one source, often *interleaved*
   with sane prints. Guard: drop rows with `mc/liq > 2000` (the real distribution sits at
   1e0–1e2 with a clean bimodal junk lump at 1e4), plus a ±3-point windowed-median filter (8x).
   Before this guard the "1M continuation" read 77% and p99 max-after was 52,000x.
2. **Gap-crossings.** With sparse coverage a path jumps 300k -> 2.5M between prints; that mint
   "crossed 1M and instantly 2x'd" without ever being tradeable at 1M. Guard: the crossing print
   must be <=1.5T with the previous print <=30 min earlier.

## 2. Crossing analysis: the escape-velocity question

### 2a. The naive table (kept deliberately — this is what eyeballing charts shows)

Resolved race = which came first after the cross, 2T ("cont") or T/2 ("fall"):

| T | resolved | cont | fall |
|---|---|---|---|
| 100k | 752 | **53%** | 47% |
| 250k | 470 | 55% | 45% |
| 500k | 268 | 64% | 36% |
| 1M | 185 | **69%** | 31% |
| 2M | 106 | 74% | 26% |
| 5M | 44 | 66% | 34% |

A beautiful monotone gradient — and it is **survivorship, not physics**. The radar's non-gmgn
sources (gecko-new etc.) sight a coin *while it pumps* and go quiet when it stalls: in that "cold"
cohort the race resolves 61 cont vs 4 fall at 1M with median 5.9h coverage, while the
gmgn-tracked ("enriched") cohort — median 79h coverage, 3,270 post-cross points, watched through
its whole decline — resolves 17 cont vs 51 fall. Falls in bursty-coverage coins are simply never
observed. Any chart-eyeball or trending-feed intuition has exactly this bias baked in, which is
likely where the hypothesis comes from.

### 2b. Corrected: competing-risks (Aalen–Johansen) estimate, censoring at coverage end

P(reach 2T first) vs P(fall to T/2 first) after a decision-point-clean crossing:

| T | cohort | n | cont@24h | fall@24h | cont@96h | fall@96h |
|---|---|---|---|---|---|---|
| 100k | enriched | 511 | 36% | 50% | 38% | 56% |
| 250k | enriched | 305 | 28% | 56% | 30% | 62% |
| 500k | enriched | 157 | 26% | 48% | 29% | 61% |
| **1M** | **enriched** | **92** | **18%** | **43%** | **21%** | **65%** |
| 2M | enriched | 54 | 16% | 27% | 30% | 42% |
| 5M | enriched | 21 | 10% | 39% | 10% | 56% |
| 1M | cold (biased up) | 132 | 74% | 14% | 74% | 14% |
| 1M | all | 224 | 45% | 24% | 47% | 42% |

**There is no escape-velocity band.** In the trustworthy cohort the cont/fall ratio *worsens*
almost monotonically with the level; $1M is locally the worst (0.32 cont:fall odds). The honest
bracket for the truth at 1M is [21%, 74%] with the low end far better measured; even the pooled
"all" estimate (47%/42%) gives no premium over the 100k–500k bands. Small-n wobble at 2M
(n=54, 57% unresolved at 24h) does not rescue the story, and 5M is worst of all.

Supporting numbers (enriched, clean crossings):

- Median max-after at 1M: **1.68x** (q75 2.32x, p90 5.42x, best 16.9x, n=68 resolved). The typical
  1M-crosser tops out near **1.7M** — there is usually *some* fuel, just far less than 2x.
- Time-to-2x for the winners at 1M: median 3.6h. Time-to-half for the losers: median 4.7h. At 500k:
  63m vs 2.0h. The race is hours, not minutes — no need to decide at the cross itself.
- Ladder conditionals (raw, both cohorts): P(cross next band | crossed this one) ~ 37–46%
  everywhere, flat. Compounding: only **4%** of clean 100k-crossers ever printed 1M in coverage.

## 3. Traction predictors at the crossing moment

Tested on enriched decision-point crossings (features from the crossing sighting itself:
vol_m5/vol_h1, liq, age, tape_organic, flow_breadth, whale_net_sol, large_buyers,
gmgn top10-holder/visiting/renowned/hot/kol/smart/signal counts, source count, boost/paid-profile,
score/safety/mom/trend). Pooled 500k–2M for n (base cont 32%, n=225; 1M alone: 17 cont vs 51 fall):

| rule at cross | fires | cont rate | read |
|---|---|---|---|
| base | 225 | 32% | — |
| `tape_organic >= 75` | 46 | **39%** | best positive; and `tape < 75` = **13%** (2/15) — organic tape is the only feature whose *absence* is a clear fold signal (coverage only 27%) |
| `vol5 >= 150k` | 24 | 42% | mild positive at altitude (opposite sign to the micro +50%-mark finding — but n=24) |
| `liq >= 200k` | 9 | 44% | deep book helps; tiny n |
| `top10 < 0.12` | 29 | 41% | tighter holder concentration helps |
| `age >= 24h` | 92 | 28% | old coins re-crossing continue less |
| `smart_buy_count >= 1` | 146 | **27%** | smart-money presence at the cross is NOT a hold signal (below base) |
| `kol >= 1`, `hot >= 1`, `boost`, `visiting`, `renown`, `score`, `mom` | — | 29–36% | no separation; composite score again predicts nothing |
| `whale_net`, `large_buyers`, `fb` | — | — | coverage too thin at these sizes (n<=38), no verdict |

**Nothing separates strongly.** The quartile tables agree: cont vs fall distributions overlap on
essentially every feature (vol5 med 25k vs 18k, visiting 55 vs 47, mom 80 vs 81...). With 71
continuers and ~25 candidate rules, the 39–44% cells are within multiple-testing noise. Do not
wire a "traction at 1M" gate off this window; re-test after 2–3 more weeks.

## 4. Ladder comparison on dense entry paths (24h horizon)

878 entry-kind shadow marks (green/fresh-green/copy-taken/convergence), dense cleaned paths for
452 mints, 325 validated against shadow p15/p60 within 2x (83 dropped), deduped to earliest mark
per mint; **150 armed** (path touched 1.5x within 24h; the un-armed 175 are identical under every
variant). 32 paths peaked >=5x. Exits at trail level, 2-tick confirm, mark-to-market at last
sighting if never stopped. Entry mcap: median **24k** (q25 10.5k, q75 39k) — only 11/214 armed-ish
paths ever touch $1M, 7 touch $2M.

| ladder (n=150 armed) | avg | med | elite kept >=5x | elite avg | % red (<0.9x) | avg w/o top1/top2 |
|---|---|---|---|---|---|---|
| hold-24h | 1.62x | 0.36x | 13/32 | 5.89x | **71%** | 1.48 / 1.34 |
| (a) ghost moonshot (bank 25% @1.5x, 50%->30% @5x) | 2.06x | 1.22x | 12/32 | 5.05x | 0% | 1.90 / 1.78 |
| (b) mcap-aware (rungs off above band, tighten on band-stall/2-band fall) | 2.04–2.06x | 1.21x | 11–12/32 | 4.98–5.02x | 1% | 1.88 / 1.77 |
| (c) stake-anchor: bank 43.3% @1.5x (recovers 65% of stake), ride rest wide->tight | 2.01x | **1.32x** | 6/32 | 4.43x | 0% | 1.89 / 1.78 |
| (c2) literal "ride 35%": bank 65% @1.5x | 1.96x | **1.44x** | 3/32 | 3.70x | 0% | 1.86 / 1.78 |
| (d) band-fail stop @1M: above band exit only if mcap loses half of highest 2x-ratcheted band | **2.12x** | 1.21x | 12/32 | **5.35x** | 0% | **1.96 / 1.85** |

- **(b) as specified is a no-op at current entry sizes**: from a 24k entry, $1M is 40x — the band
  logic activates on ~6% of armed positions. Tested at 250k/500k/1M bands: never beats (a),
  and turning the bank rung off above-band adds red finishes (round-trips that never banked).
- **(c)/(c2)** trade tail for median, exactly as expected: median rises to 1.32x/1.44x
  (vs 1.22x) but elite-kept collapses 12 -> 6 -> 3 of 32 and expectation drops. The user's variant
  is the *consistency* choice, dominated on expectation — same verdict as the winner study's
  "bank 50%" row. (Note: "recover 65% of stake, ride 35%" is ambiguous; both readings tested.)
- **(d)** is the only variant that beats (a) — avg 2.12x vs 2.06x, elite avg 5.35x vs 5.05x, red
  0%, and the edge survives dropping top-2 outliers (1.85 vs 1.78). But it is carried by the
  **9** paths that touched 1M (there: 3.39x vs 2.35x); at a 250k band it *loses* (3.09x vs 3.47x,
  17% red) — consistent with §2's finding that low bands have no escape property. Treat (d) as an
  interesting n=9 anecdote in tension with the market-level fallback rates, not as a wiring order.
- Per entry-mcap bucket: <100k n=132 mirrors the headline; 100–250k (n=10), 250k–1M (n=5), >=1M
  (n=3) are too thin to rank — no evidence the ladder should change with entry mcap yet.

## 5. Verdict on the hypothesis

1. **"Breaks $1M => fuel to run"**: not supported. Corrected continuation-before-halving at 1M is
   ~21–30% in the well-covered cohort — lower than at 100k–500k. The apparent escape velocity is
   coverage survivorship: you see the runners, not the corpses (the naive table is the eyeball view).
2. **The defensible weak version**: the median clean 1M-crosser overshoots to ~1.7M before topping,
   and the losers take median ~4.7h to halve. Market-dumping *into* the cross is unnecessary;
   selling into the overshoot with the existing trail already captures this.
3. **"Exiting below $1M doesn't make sense"** as a hold rule: 96% of clean 100k-crossers never
   see 1M; holding everything to 1M-or-bust ends 71% red. The ghost moonshot ladder's banked
   25% + wide trail remains the best-expectation policy tested; the only mcap-aware tweak worth
   *watching* (not wiring) is (d): once genuinely above $1M, replace peak-trailing with
   "exit when the level fails" (half-of-highest-band, 2x ratchet, 2-tick).

## 6. Caveats

- **One week, one regime** (Jul 4–11). All continuation rates, thresholds, and ladder rankings are
  in-sample for this window; the winner study's shrinkage warning applies double here.
- **Censoring is informative.** AJ assumes coverage ends independently of fate; radar drops boring
  coins, so even the "enriched" cont estimates are more likely over- than under-stated. The cold
  cohort brackets from above (74%) but is severely biased; truth at 1M plausibly sits at 25–45%.
- **Small n at altitude**: 92 enriched 1M crossings, 68 resolved, 17 continuers; predictor cells
  n<=46. The ladder band comparison rests on 9–30 band-touching paths, 2 of them monsters.
- **Sighting-vs-fill optimism**: paths are radar sightings, not fills; trail exits assume fill at
  trail level; no slippage/fees modelled. At 1M+ mcap (med liq ~200k) this is kinder than at micro,
  but hold-24h "avg 1.62x" style numbers are still mark-to-market at the last *sighting*.
- **Survivorship in radar coverage**: the whole universe is conditioned on the radar sighting a
  coin >=10 times — quiet grinders that crossed 1M without ever trending are invisible, both as
  continuers and as fallers.
- **Feature coverage confound**: gmgn-derived features exist mostly on gmgn-sourced sightings;
  "all-zero gmgn" means *unmeasured*, not "cold". Predictor tables therefore use the enriched
  cohort only; tape/fb/whale/lb coverage inside it is 27–55%.
- Crossing = *first* from-below cross per mint per threshold; re-crossings after a halving are not
  re-counted. p240-style 4h horizons in the winner study vs 24h here: numbers are not directly
  comparable across the two reports (hold-4h 2.25x there vs hold-24h 1.62x here is horizon, not
  regime).
