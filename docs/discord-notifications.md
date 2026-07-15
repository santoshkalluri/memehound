# Discord trade notifications (30-second setup)

Live messages whenever memehound buys or sells, plus an active-positions
footer on every push and a 6-hourly holdings heartbeat during quiet
stretches. Read-only, zero dependencies, no bot account — it's a plain
channel webhook.

## Setup

1. In Discord, pick (or create) the channel you want the feed in.
2. Channel **Settings → Integrations → Webhooks → New Webhook → Copy Webhook URL**.
3. Paste it into `config.yaml`:

   ```yaml
   discord:
     webhook_url: "https://discord.com/api/webhooks/…"
     heartbeat_h: 6        # holdings summary when nothing traded (0 = off)
   ```

4. Start it:

   ```bash
   systemctl --user enable --now memehound-discord
   ```

That's it. Leave `webhook_url` empty and the service exits quietly — it
never flaps and never needs to be disabled first.

## What the messages look like

```
🟩 BUY HBULL 0.066 SOL @ $0.001163 (whale-fomo)
   ✓ no flags at entry
🟩 BUY csdn 0.070 SOL @ $0.000152 (whale-fomo)
   ⚠ phase: distribution · buyers-in 0/100 · quorum 1/2
🟢 SELL HBULL 50% @ $0.00237 (+104%, take-profit-half) pnl +$1.45
🔴 SELL febu @ $0.003195 (momentum-fade) pnl -$0.13
📊 holding 3: HBULL +42% (S💎) · febu -8% · BULLCAT +5%
```

Every **BUY** carries an evidence line — the red flags the bot knew at
entry (`⚠ …`), or `✓ no flags at entry` when the sheet was clean. The
flags are: phase = distribution/decline, first buyers mostly sold out,
convergence quorum below 2, entry far above where the coin was first seen,
and a low organic-tape reading. Unknown fields never flag and never clear —
a missing check reads `·unknown`, not "fine". (This is the csdncijsnd
lesson: the kill list was in our own records at entry time, unread.)

Every trade batch ends with the `📊` footer (unrealized move per open
position, computed from the position's recorded price path; the leader's
tier + hands badge where the via names one). If nothing trades for
`heartbeat_h` hours, the footer is sent on its own with a
`(HH:MM heartbeat)` stamp.

## Notes

- The pusher follows `data/ledger.jsonl` by byte offset (rotation-safe,
  restart-safe via `data/discord-push-state.json`) — it never replays old
  history when first enabled, and never misses a row across restarts.
- It reads the trader's files and writes none of them. It cannot trade,
  hold, or sell — display only.
- Trades that land within ~2 s push as one message; messages split at
  Discord's 2000-character cap.
