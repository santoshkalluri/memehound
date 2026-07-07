# Stop-Loss Rebound Observation - 2026-07-06

## Observation

A token can hit memehound's `-35%` stop-loss, get closed, and later recover or pump. That does not mean the stop-loss was wrong by itself. It means the bot needs to record whether stopped-out tokens later recover often enough to justify a controlled re-entry rule.

## Current Behavior

- Open position exits at `-35%` via `stop-loss`.
- The mint is marked recently closed.
- Re-entry is blocked during the cooldown window.
- After cooldown, memehound can only re-enter if a fresh valid signal appears again.

## Risk

Immediate re-entry after a stop can chase dead-cat bounces and rugs. But never re-entering can miss real rebounds after a shakeout.

## Future Improvement

Track every stopped-out mint for a post-exit window and record:

- max recovery after stop-loss
- time to recovery
- whether smart wallets bought again
- whether liquidity/rug risk improved or worsened
- whether rebound entries would have been profitable after slippage

Only consider re-entry when there is new evidence, not price bounce alone.
