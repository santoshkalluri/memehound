# memehound 🐕

Solana memecoin radar + smart-wallet scout + copy-trader. One process, zero
API keys required, **paper trading by default**.

**v2:** realtime WebSocket wallet feed (~1s copy latency, polling as safety
net), wallet-cluster detection (coordinated wallets can't fake convergence),
auto-scout that grows the smart-money list while you watch, break-even stops,
dead-token write-offs, score-velocity sparklines, optional webhook alerts.

```
┌─────────────┐   ┌──────────────┐   ┌─────────────┐   ┌──────────────┐
│   SCANNER    │   │   SAFETY     │   │   TRACKER   │   │    TRADER    │
│ DexScreener  │──▶│ authorities  │   │ poll wallets│──▶│ copy entries │
│ GeckoTerminal│   │ holders      │   │ parse swaps │   │ convergence  │
│ Pump.fun     │   │ RugCheck     │   │ from balance│   │ sizing+exits │
│ DEX boosts   │   │ honeypot     │   │ diffs       │   │ breakers     │
└─────────────┘   │ round-trip   │   └──────▲──────┘   │ shadow ledger│
                  └──────────────┘          │          └──────────────┘
                                     ┌──────┴──────┐
                                     │    SCOUT    │  finds & grades the
                                     │ PnL grading │  wallets worth copying
                                     └─────────────┘
```

## Quick start

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python run.py scan                 # one radar sweep
.venv/bin/python run.py check <MINT>         # deep-dive a token
.venv/bin/python run.py wallet <ADDR>        # grade any wallet's recent trading
.venv/bin/python run.py scout                # discover + grade smart wallets
.venv/bin/python run.py watch                # the full dashboard (Ctrl-C to stop)
.venv/bin/python run.py report               # PnL + signal quality
```

Strongly recommended (free): a [Helius](https://helius.dev) RPC key —
`export MEMEHOUND_HELIUS_KEY=...` — makes wallet tracking/scouting ~10x
faster and unlocks holder-concentration checks the public RPC starves.

## What it actually does

**Radar.** Merges four discovery feeds (DexScreener token profiles, paid
boosts, GeckoTerminal new + trending pools, Pump.fun when reachable). A token
surfacing on several feeds within minutes is itself a signal.

**Contract checks.** The mint account is read raw from chain: mint/freeze
authority (hard vetoes if live) — and **Token-2022 extension traps**:
`permanentDelegate` (creator can seize your tokens), `transferHook`
(arbitrary code on every transfer — sells work today, blocked tomorrow),
`nonTransferable`, frozen-by-default, and on-chain transfer taxes. The traps
are hard 🔴 vetoes: they're honeypots on a timer that no instant buy/sell
probe can catch.

**Safety scoring (0–100).** Mint/freeze authority renounced (on-chain),
holder concentration excluding the pool vault, RugCheck risk report, and a
**honeypot probe**: quote a buy *and* a sell through Jupiter before ever
entering — if a round-trip wouldn't return ≥70%, you were never getting out.
Hard vetoes: freeze authority live → 🔴 always; can't sell → 🔴 always.

**Tape forensics.** Wash operators fake exactly the signals buyers screen
for — renounced authorities, spread holders, sellability, volume. What they
can't cheaply fake is the statistical fingerprint of a real crowd: buyer
breadth (recycled wallets), size diversity (bots repeat exact SOL amounts),
arrival timing (metronomes vs Poisson-messy humans), and ping-pong churn
(buy volume from wallets that also sell in-window). One GeckoTerminal trades
call per token feeds an organic score 0–100; below the floor (default 40) a
token can NEVER go 🟢 no matter how good the rest looks — a manufactured
crowd means you're volunteering to be the operator's exit liquidity. Unknown
tape is never treated as guilty. The score rides along in every shadow-ledger
snapshot, so `report` accumulates the evidence of whether authenticity
predicts outcomes. Wash "winners" are also excluded from scout discovery —
their profit-takers are the operators' own wallets.

**Momentum scoring (0–100).** Volume acceleration (5m vs 1h), buy/sell
pressure weighted by tape depth, healthy-vs-chasing price action, freshness,
source overlap, smart-money inflow. 🟢 requires BOTH axes to clear the bar.

**Scout.** Hunts where smart money is *provably standing*: tokens that
already pumped (+40% h1 / +80% h24 with real liquidity), reading their recent
tape for wallets doing pure sells — profit-takers cashing out into strength.
That prior beats sampling random signers on hot pairs (measured: 25/26
hot-pair candidates had zero closed round-trips — bots and snipers), which is
kept only as padding. Each candidate's last swaps are rebuilt from raw
pre/post balance diffs (works across every DEX, no program decoding), scored
for realized PnL / win rate / hold times, and only wallets with a provable
record (default: ≥4 closed, ≥55% wins, ≥0.5 SOL net) earn a spot in
`data/tracked.json` — 💰 in the label marks the winner-seller channel, and
`report` shows which channel actually produces passers. With a Birdeye key
in config, a third channel (🐦) lets their gainers/top-traders lists
NOMINATE wallets — filtered to positive *realized* PnL (their headline
number is mark-to-market fantasy) — but the chain grader alone decides. Winner-sellers get
graded at 2× history depth (they earned the deeper read — it both rescues
selective traders and exposes lucky ones), and near-misses (2 of 3
thresholds) are re-checked at ¼ the regrade TTL instead of freezing with the
zero-trade bots. Expect most candidates to fail — that's the point. Rerun
it; the bar stays up so the list stays honest.

**Trader database + smart inflow.** Every wallet the scout has ever graded
(900+ and counting) is tiered into proven / promising / known-loser — chain
evidence, no external labels. The tape already fetched for authenticity is
crossed against that database, so every radar token carries a live answer to
"are provably profitable traders buying this right now?" (🧠 on the board,
🧲 alert at quorum) — and the inverse: proven losers piling in is exit
liquidity arriving, and costs momentum points. When ≥2 proven wallets buy
inside one tape window, a paper lane takes the entry at full size — the
strongest discovery signal the tool produces, measured in the shadow ledger
like everything else.

**Tracker.** Realtime: one WebSocket subscription per tracked wallet — the
node pushes every confirmed transaction the moment it lands (~1s copy
latency). A relaxed polling sweep runs underneath as the safety net, sharing
one dedupe set. Hyperactive bot wallets get flood-guarded to polling pace so
they can't starve the pipeline. First sighting only sets a cursor — history
is never replayed into the trade engine.

**Clusters.** The scam defense: wallets that co-buy the same mints within
minutes of each other, repeatedly, get unioned into one entity. "Convergence"
then counts independent *clusters*, not wallets — five sock-puppets pumping
their own launch look like five confirmations to a naive copy-bot and like
exactly one opinion to memehound.

**Trader.** On a tracked BUY: safety gate → honeypot gate → size by score
(0.5–1.5× base), capped by max-per-trade, daily budget, and ≤2% of the pool's
5-minute volume so the exit is real. **Convergence** (≥2 *independent* smart
clusters buying the same mint within 30 min) boosts size — the strongest
signal this tool produces. A paper-only **fresh-green** strategy takes
half-size entries on brand-new 🟢 tokens so the book gathers evidence even
while tracked wallets sleep (never in live mode, never re-buying a mint
within an hour of closing it).

**Conviction Engine (how it decides to sell).** No single trigger owns the
exit. Every open position carries a live conviction score (0–100) fused from
five signals: net SOL flow of ALL tracked wallets in the mint (any smart
seller hurts, the copied leader most), live tape pressure, pool liquidity vs
entry (the rug precursor), token score vs entry (thesis decay), and drawdown
from peak. As conviction degrades the exit is *graduated*: trim 25% → sell
half → full exit, each stage once — and trims/fades only ever take
profit (360 measured red fades netted pennies and shook us out of
later winners; losing positions belong to the hard reflexes). Reflexes still override judgment: hard
stop-loss, liquidity-rug (pool lost half its depth → out now), break-even
lock (once +50%, never red), take-profit-quarter at +40% (most peaks
never see +100% — bank the mid-size run), take-profit-half + trailing
moonbag, max-hold,
and the **dead-token reaper** — no price/route for 10 minutes books the loss
for real so the breakers see the truth. `follow_leader_sell: soft|hard|off`
sets whether the leader's exit is one input (default) or a hard trigger.
Circuit breakers stop all entries after a daily loss cap or loss streak.

**Auto-scout.** Inside `watch`, the scout re-runs every 20 min against the
current hottest pairs, skipping every wallet graded in the last 24h
(`data/graded.json` remembers losers so budget goes to new blood). Wallets
that pass are tracked — and subscribed on the realtime feed — immediately.

**Shadow ledger.** Every 🟢 and every convergence signal is phantom-recorded
and re-priced at +15m/+1h/+4h even when not traded. `report` shows the hit
rate — the tool builds evidence about itself. If its signals don't beat a
coin flip *in paper*, you have your answer for free.

## Going live (read this twice)

Live execution (Jupiter swap + local signing) stays OFF unless **all three**:

1. `config.yaml` → `live_trading: true`
2. `watch --live`
3. `export MEMEHOUND_PRIVATE_KEY=<base58>` (never written to disk or logs)

Even then: hard caps from config apply to every order. Use a burner wallet
funded with only what you're prepared to lose entirely.

## The honest part

Most memecoins go to zero. Wallet performance decays; copy-trading executes
*after* the leader, so your fill is worse than theirs by construction; public
RPC latency costs real seconds; known-profitable wallets get baited. The scout
run you'll do today will likely reject 10/10 wallets — that is the tool
working correctly, not failing. Paper-trade until `report` proves an edge
over a meaningful sample. If it never does, it just saved you money.

## Running in production

```bash
./install-service.sh        # systemd user service: auto-start, restart on crash
sudo loginctl enable-linger $USER   # once — keeps it alive across reboots
memehound status            # health check (exit 0 healthy / 1 attention — cron it)
.venv/bin/python -m pytest  # 34-test suite; run after any change
```

Ops facts: state writes are atomic (crash-safe), SIGTERM flushes state before
exit, `watch.log` rotates at 10 MB, the trade ledger archives at 20 MB, every
cache is bounded for multi-week runs, and per-scan errors land with full
tracebacks in `data/errors.log` without killing the daemon. Back up the
`data/` directory — it is the entire memory of the system (positions, graded
wallets, clusters, shadow ledger, audit trail). `config.yaml` holds your RPC
key and is gitignored; `config.example.yaml` is the shareable template.

## Layout

```
memehound/
  http.py      shared client: per-host rate limits, retries, fast-fail 429s
  sources.py   DexScreener / GeckoTerminal / RugCheck / Jupiter / Pump.fun
  rpc.py       Solana JSON-RPC + the balance-diff swap parser
  scanner.py   feed merge -> enrich -> rank
  safety.py    enrichment cache + fusion scorer (safety × momentum)
  tracker.py   wallet polling -> WalletEvents
  scout.py     wallet discovery + realized-PnL grading
  trader.py    copy engine, sizing, exits, breakers, shadow ledger
  live.py      triple-gated Jupiter executor
  app.py       CLI + dashboard
data/          tracked.json, trader_state.json, ledger.jsonl (audit trail)
```
