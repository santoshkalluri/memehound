# Runner Age And Partial Sell Observation - 2026-07-06

## Observation

The positions UI previously displayed held age incorrectly for long-running trades. It rounded the hour component instead of flooring it, so a position open for `347m` could display as `6h47m` instead of `5h47m`. That made trades such as KL look like they were already beyond the `360m` max-hold window when they were not.

Do not diagnose max-hold behavior from old screenshots that used the broken display. Use the exact `opened` timestamp or the corrected `fmt_age()` output.

## Fix Recorded

- `memehound/ui.py::fmt_age()` now floors hours and keeps minutes separate.
- Regression test added: `fmt_age(347) == "5h47m"`.
- Verification run passed: `46 passed` in `tests/test_ui_and_config.py`.

## JNF Runner Behavior

JNF did not simply fail to sell. Memehound took partial profit multiple times and left a runner.

Observed sequence:

- Bought JNF at about `$0.00002677`.
- Sold `25%` at about `$0.00002912`, realized about `+$0.25`.
- Sold `50%` of the remaining position at about `$0.00003041`, realized about `+$0.58`.
- Sold `50%` of the remaining position at about `$0.00005713`, realized about `+$2.43`.

Important detail: sell percentages are applied to the remaining position, not always to the original size. After `25%`, then `50%`, then `50%` sells, about `18.75%` of the original position remains as the runner.

## Current Exit Meaning

After profit has been taken, the remaining runner is expected to keep riding until one of the real exit conditions fires:

- trailing stop from peak
- hard rug / unsellable route
- conviction collapse
- dead token / no route handling
- configured max-hold window

This is a valid "let the winner run" behavior, but it must be shown clearly in the UI so a profitable runner is not mistaken for a stuck unsold trade.

## SAPIJIJU Runner Case

SAPIJIJU was a confirmed runner and is the clearest current example of the trade engine catching a large move while still leaving meaningful upside on the table.

Observed sequence from `data/ledger.jsonl` and `data/trader_state.json`:

- `15:19:53`: bought `0.1233 SOL` at `$0.00020239099999999998` via `copy:HwoUch`.
- `15:20:18`: sold `25%` at `$0.00026279541122998737`, about `+30%`, realized `+$0.76` as `conviction-trim`.
- `15:23:31`: sold `50%` at `$0.0006566045573555442`, about `+224%`, realized `+$8.57` as `take-profit-half`.
- `15:41:06`: sold the rest at `$0.0014354142404908233`, about `+609%`, realized `+$23.26` as `trailing-stop`.

Final realized PnL was `+$32.59` on about `$10.18` paper entry. The saved peak price was `$0.0029983648216732298`, about `+1381%` from entry, implying peak mark-to-market upside of about `+$140.68` if the original position had been held through the top.

Product lesson: Memehound correctly identified and traded the runner, but the exit ladder converted a potential monster into a solid banked win. This is not a failed trade; it is evidence that runner handling needs a clearer post-profit policy: show banked profit separately from runner giveback, and consider a more explicit moonbag / dynamic trail mode for high-conviction runners.
