# Bot Improvement Research Observation

Date: 2026-07-06

## Observation

Memehound's current direction is sound: volume, KOL/social flow, rug signals,
copy-wallet flow, and safety checks are already connected. The next improvement
should not be "add more random indicators." The highest-value work is improving
truth quality, manipulation detection, execution reliability, and calibration.

## Priority Build Order

1. Fill/PnL confidence layer

   Current API lag means paper PnL is sometimes an estimate. A bad or uncertain
   PnL result is not proof of rug. Add `pnl_confidence` states such as
   `confirmed`, `quoted`, `stale`, and `unknown`, and prefer confirmed swap
   transaction fills for live trading.

2. Volume-quality/manipulation score

   Raw volume can be fake or low quality. Add a score based on unique buyers,
   repeat-wallet churn, buy/sell imbalance, trade-size repetition, volume to
   liquidity ratio, burstiness, and same-wallet ping-pong. This should separate
   real demand from wash volume.

3. Execution router hardening

   For live trades, execution quality matters more than tiny scoring changes.
   Add quote freshness checks, price-impact caps, priority-fee handling, route
   re-check before submit, Jito/MEV-protected send options, and classified
   failure reasons.

4. Social/KOL quality score

   KOL/social should be treated as attention, not truth. Track KOL freshness,
   KOL history after calls, paid-call patterns, KOL overlap with volume spikes,
   and whether the same KOL/source repeatedly precedes dumps.

5. Backtest and shadow calibration

   Every decision should be replayable: features at decision time, decision
   taken, 15m/1h/4h outcome, source that caused entry, and counterfactual
   result. Tune thresholds from memehound's own ledger instead of vibes.

## Do Not Do

- Do not buy just because KOL/social/volume is high.
- Do not trust raw volume without quality checks.
- Do not treat GMGN rug ratio as hard rug by itself.
- Do not confuse normal PnL exits or API-lag losses with rug evidence.
- Do not put LLMs in the fast execution path.

## Source Notes

- Jupiter swap docs: transaction landing benefits from priority fee,
  compute-unit estimation, dynamic slippage, and alternative broadcasting.
  https://dev.jup.ag/docs/swap/v1/send-swap-transaction
- Solana fees docs: priority fees increase the likelihood a leader schedules a
  transaction ahead of competing transactions.
  https://solana.com/docs/core/fees
- Jito low-latency send / MEV protection docs: useful for fast landing and
  MEV-protected routes.
  https://docs.jito.wtf/lowlatencytxnsend/
  https://solana.com/developers/guides/advanced/mev-protection
- GMGN CA security docs: rug probability is holder-analysis based, not proof of
  rug by itself.
  https://docs.gmgn.ai/index/ca-security-checks
- DEX Screener docs: token profiles, boosts, ads, token pairs, and rate limits
  are available for richer source/context handling.
  https://docs.dexscreener.com/api/reference
- Helius docs: webhooks can reduce polling and provide event-driven on-chain
  updates.
  https://www.helius.dev/docs/webhooks
- Birdeye docs: market/trade/wallet APIs have explicit rate/package limits that
  should shape any optional enrichment lane.
  https://docs.birdeye.so/docs/per-api-rate-limit
- Research papers reviewed: NBER crypto wash-trading paper, Hamrick/Gandal
  pump-and-dump ecosystem paper, and Twitter pump-and-dump event-study paper.
