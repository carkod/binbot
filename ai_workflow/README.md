# Local exit-parameter workflow

The first stage wires Telegram proposals to the same HTTP operations as the
terminal's **Update deal** action. It is ready for a later Codex advisor and
15-minute scheduler; those are not started or implemented by these commands.

The approval transport lives here because `TelegramDelivery.send()` in the
published pybinbot package does not accept inline buttons or receive callbacks.
It uses the already-installed `python-telegram-bot` library directly. No local
pybinbot override or new shared release is required.

## Configuration

Files load in this order, with shell variables taking final precedence:

1. `~/binquant/.env`
2. `~/binquant/.env.local`
3. `<binbot>/.env`
4. `<binbot>/.env.local`
5. `<binbot>/ai_workflow/.env`

Required variables:

- `BINBOT_TERMINAL_API_BASE_URL`: production API base, including `/api`.
- `BINBOT_TERMINAL_API_TOKEN`: bearer token for that API.
- `TELEGRAM_BOT_KEY`: Telegram bot token; Telethon API ID/hash are not needed.
- `TELEGRAM_USER_ID`: numeric destination chat ID.

Optional variables:

- `BINBOT_TERMINAL_URL`: dashboard base; defaults to the API base without `/api`.
- `AI_WORKFLOW_TELEGRAM_APPROVER_ID`: numeric Telegram user allowed to decide.
  Defaults to the destination ID for a private chat; required for groups.

Credentials are not passed to a model. Configuration representations hide tokens.
SQLite, its journal files, and the listener lock live inside `ai_workflow/` and
are ignored by Git. Default database: `ai_workflow/state.sqlite3`.

## Run locally

From the binbot repository root, run the approval listener:

```bash
uv run python -m ai_workflow.main listen
```

In another terminal, send a real proposal using an existing bot UUID and your
chosen values:

```bash
uv run python -m ai_workflow.main propose \
  --bot-id <existing-bot-uuid> \
  --stop-loss 2.5 \
  --trailing-deviation 1.0
```

Omitted parameters retain their current values. The message includes only changed
parameters, old/new values, the requested `/bots/futures/new/<symbol>` link, and
Approve/Deny buttons. That link is the new-bot page; the proposal itself always
targets the stored existing bot UUID. Proposals expire after 15 minutes by default
(`--expires-minutes 1..60`). Successful replacement messages supersede old buttons.

Only run one callback receiver for this Telegram bot. Startup refuses an existing
webhook and locks this workflow against duplicate local listeners. Other apps
can keep sending notifications with the same bot, but must not also poll updates.
Stop the foreground listener with Ctrl+C. An interrupted listener can restart;
unexpired pending approvals remain in SQLite.

## Approved production updates

The listener accepts decisions only from the configured user, chat and exact
proposal message. It claims a pending proposal in a SQLite transaction so repeat
button presses cannot repeat its writes. Denied, expired and superseded proposals
cannot apply.

For approval, the worker fetches the current production bot, verifies the original
parameters still match, and requires an active futures bot named `terminal` with
`dynamic_trailing=False`, a filled entry, existing orders, and no pending sizing
order. It then runs the terminal's flow:

1. `PUT /bot/<uuid>` using the latest bot settings plus the approved changes.
2. Recheck the saved bot is still eligible and has the approved parameters.
3. `POST /bot/activate/<uuid>` to update the deal and exchange protection.
4. Fetch the bot again to confirm the resulting parameters.

This deliberately uses existing manual-update semantics: the API resets an armed
trailing stop before recalculating protection. `name="terminal"` alone does not
disable automatic updates; `dynamic_trailing` must also be false. Streaming still
executes price-based protection and lifecycle exits.

The API operations are separate requests, just as in the dashboard; this is not
an atomic production update. A bot may change between requests. Failures and
timeouts are not retried automatically because the outcome of a write may be
unknown. Inspect the bot before creating a fresh proposal. An interrupted
`applying` proposal likewise requires inspection rather than replay.

## Next stage: fresh production market context and Codex

Local computation does not mean local or stale market data. Each future assessment
must fetch fresh production data, record observation timestamps, and retain
stale/partial/gap information. Recheck bot state again at approval time.

Include symbol metadata, position and current protection, symbol CVD with raw
taker-buy/taker-sell notionals and coverage, market-wide CVD and breadth, live
candles across timeframes, ATR, Bollinger bands, RSI/MACD, moving averages,
direction/oscillation, order-book spread and bid/ask depth, liquidity relative to
position notional, and recent trade buying/selling pressure. Use notional and
contract multipliers correctly; leverage is not a PnL multiplier.

Production API already exposes `/charts/cvd-symbol`, `/charts/cvd-aggregate`,
`/charts/market-breadth`, `/symbol/<symbol>`, bot state and futures position/order
proxies. Book/tape/candle data need authenticated production read proxies if all
inputs must pass through binbot API. Add the corresponding client functions here
and API proxies before connecting the advisor. Do not replace unavailable data
with zeros or rely on an old local snapshot. Small indicator/regime calculations
can run locally on the newly fetched candles without importing binquant.

The future scheduler will enumerate all active KuCoin futures bots. Automatic
application remains limited to the manually managed `terminal` bots described
above. Codex supplies a structured proposal; Telegram remains the approval gate.
