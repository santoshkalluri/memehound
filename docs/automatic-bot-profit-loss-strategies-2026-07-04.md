# Automatic Bot Profit/Loss Strategy Notes

Date: 2026-07-04

Purpose: capture the research discussion about how automatic trading bots
generally make money, lose money, and manage exits, so Memhound can use the
same lessons for its four-trader architecture.

## Key Finding

Automatic bots are mostly position-management machines. Entry matters, but the
durable edge comes from strict position sizing, automatic exits, cooldowns,
drawdown guards, and knowing which market regime a strategy is built for.

Memhound should not only ask "should I buy?" It should also assign every entry
to a clear exit owner: safe-play exit, TA/trend exit, copy-trade exit, or degen
exit.

## Bot Types Checked

### Grid Bots

Profit strategy:
- Define a price range.
- Place repeated buy/sell levels inside the range.
- Capture small volatility swings by buying lower grid levels and selling
  higher grid levels.

Loss strategy:
- If price breaks below the lower range, the bot can become fully stuck in the
  asset.
- Good implementations use stop-loss, take-profit close, slippage control,
  range limits, and sometimes trailing-up ranges.

Sources checked:
- Pionex Grid Trading Bot:
  https://support.pionex.com/hc/en-us/articles/45085712163225-Grid-Trading-Bot
- Bitsgap Grid Strategy:
  https://bitsgap.com/blog/grid-trading-strategy-explained-how-to-profit-in-any-market-in-2026

### DCA / Martingale Bots

Profit strategy:
- Add more position as price moves against entry.
- Lower the average entry price.
- Exit when price rebounds above average entry by a configured profit target.

Loss strategy:
- Biggest risk is averaging into a token that keeps falling.
- Needs max position size, max DCA levels, stop-loss, cooldown, and strict
  token quality filters.

Sources checked:
- 3Commas DCA take-profit / trailing take-profit:
  https://help.3commas.io/en/articles/3108981-how-take-profit-works-smarttrade-and-dca-bots-trailing-feature-explained
- Bitsgap COMBO/DCA settings:
  https://bitsgap.com/helpdesk/article/10043546796572-Advanced-COMBO-Bot-Settings

### TA / Signal Bots

Profit strategy:
- Generate entries from indicators, price action, volume, breakouts, trend, or
  external signals.
- Optimize entry, sell, ROI, stop-loss, and trailing stop-loss rules through
  backtesting and paper trading.

Loss strategy:
- Fixed stop-loss, trailing stop-loss, custom stop callbacks, time-based stop,
  pair/token cooldown, low-profit token locks, and max-drawdown protection.

Sources checked:
- Freqtrade overview:
  https://www.freqtrade.io/en/stable/
- Freqtrade strategy callbacks / custom stop-loss:
  https://www.freqtrade.io/en/stable/strategy-callbacks/
- Freqtrade protections:
  https://www.freqtrade.io/en/2024.1/includes/protections/

### Smart Trade / Trend Bots

Profit strategy:
- Enter on configured trigger or market signal.
- Use fixed take-profit or trailing take-profit to ride the upside.

Loss strategy:
- Stop-loss limits downside.
- Trailing stop locks profit as price moves in favor, then exits when price
  retraces by a configured amount.

Sources checked:
- Pionex Smart Trade Bot:
  https://support.pionex.com/hc/en-us/articles/49724801155865-Smart-Trade-Bot
- Pionex Trailing Stop:
  https://www.pionex.com/blog/introduction-to-trailing-stop/

### Market Making / Arbitrage Bots

Profit strategy:
- Quote buy and sell orders around a reference price and capture spread.
- Cross-exchange versions make on one venue and hedge filled trades on another
  venue if profitability remains above a minimum threshold.

Loss strategy:
- Inventory drift, stale quotes, hedge failure, latency, slippage, and bad
  reference prices.
- Needs spread controls, order refresh/cancel logic, inventory skew, minimum
  profitability, and slippage buffers.

Sources checked:
- Hummingbot Pure Market Making:
  https://hummingbot.org/strategies/v1-strategies/pure-market-making/
- Hummingbot Cross-Exchange Market Making:
  https://hummingbot.org/strategies/v1-strategies/cross-exchange-market-making/

## Common Profit Tools

- Fixed take-profit.
- Multiple take-profit targets.
- Trailing take-profit, activated only after target profit is reached.
- Trailing stop-loss, which follows favorable price movement.
- Grid cycles in a range.
- DCA average-down plus rebound exit.
- Trend-following exits instead of fixed early sells.
- Spread capture for market making.

## Common Loss Controls

- Hard per-trade stop-loss.
- Trailing stop-loss.
- Stop-loss timeout to avoid instant wick exits.
- Max position size.
- Max DCA levels.
- Max open exposure per strategy.
- Daily loss cap.
- Max drawdown stop.
- Cooldown after stop-loss.
- Low-profit token/pair lock.
- Slippage controls.
- Liquidity checks before market exits.
- Backtesting and paper/dry-run before live use.

## Memhound Implication

The four-trader design should be implemented as four strategy personalities
feeding one shared risk/execution engine:

- Safe Play: strict entry, smaller sizing, hard stop-loss, trailing profit.
- Trader / TA: existing-token trend strategy using 5m, 30m, 1h, and 6h data,
  with exits on structure break, volume death, or score decay.
- Copy Trader: copies only when wallet quality and token quality both pass;
  exits through leader-sell logic plus Memhound's own TP/SL rules.
- Degen: tiny size, fast launch entries, fast principal extraction, brutal
  stops, and strict daily cap.

The shared risk manager should decide final sizing, global exposure, daily
loss stops, duplicate-token prevention, and which strategy gets credited or
blamed for each trade.
