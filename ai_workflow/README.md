# Local exit-parameter workflow

Codex assesses active KuCoin USDT futures bots immediately and every 15 minutes.
The local process fetches fresh production data, computes indicators, asks Codex
for a structured decision, and sends proposed changes to Telegram. Production
updates require an Approve callback from your configured user. Claude or Codex
can start the worker using the shared `exit-params` skill.

## Production prerequisite

Deploy the API changes providing authenticated `GET /charts/futures-market`.
Startup checks the production OpenAPI document and refuses to run without this
endpoint. This implementation does not deploy or start anything automatically.
No database migration or pybinbot release is needed.

The endpoint reads live KuCoin contract metadata, depth-100 order books, recent
executions, and completed candles: 120 × 5m, seven days × 15m, seven days × 1h and
100 × 1d. Candle requests page below KuCoin's 200-bar cap. Each source carries a
fetch timestamp or an explicit error, and HTTP caching is disabled.

The worker also reads production symbol CVD, aggregate CVD, market breadth,
symbol metadata and the exchange-position proxy. Nothing in the automatic
workflow fetches substitute data directly from an exchange on the local machine.

## Local configuration

Load order, with shell variables taking precedence for foreground commands:

1. `~/binquant/.env`
2. `~/binquant/.env.local`
3. `<binbot>/.env`
4. `<binbot>/.env.local`
5. `<binbot>/ai_workflow/.env`

Required:

- `BINBOT_TERMINAL_API_BASE_URL`: production API URL including `/api`.
- `BINBOT_TERMINAL_API_TOKEN`: production bearer token.
- `TELEGRAM_BOT_KEY`: Telegram bot token.
- `TELEGRAM_USER_ID`: numeric destination chat ID.

Optional:

- `BINBOT_TERMINAL_URL`: dashboard base; defaults to API URL without `/api`.
- `AI_WORKFLOW_TELEGRAM_APPROVER_ID`: allowed Telegram user; defaults to the
  destination for a private chat, and must be explicit for a group.
- `AI_WORKFLOW_CODEX_MODEL`: CLI model identifier available to your Codex account.
  Omitting it uses Codex's default model. Model choice is independent of API
  token pricing because this workflow uses your saved CLI login.
- `AI_WORKFLOW_CODEX_TIMEOUT`: assessment timeout, default 120 seconds (1–600).

Run `codex login` if necessary. Recurring calls reuse that login and consume your
account's allowance. The worker does not require an OpenAI API key.

## Commands

From the repository root:

```bash
uv run python -m ai_workflow.main start
uv run python -m ai_workflow.main status
uv run python -m ai_workflow.main stop
```

On macOS, `start` registers a local launchd job, so closing the initiating chat
or terminal does not stop it. The Mac must stay awake, logged in and connected.
The job reads env files, not the initiating shell's overrides. Put overrides in
`ai_workflow/.env` or use foreground mode:

```bash
uv run python -m ai_workflow.main run
```

Foreground mode also works on Linux. Both modes run the approval receiver beside
the scheduler and allow only one local receiver through `listener.lock`. Cycles
run serially on UTC quarter-hours; overruns skip missed slots, never overlap or
replay them. Ctrl+C stops a foreground process and cancels an active Codex child.

For one assessment, without Telegram messages or production writes:

```bash
uv run python -m ai_workflow.main once
uv run python -m ai_workflow.main once --symbol XBTUSDTM
```

`once` saves the actual decision and evidence in the local assessments table.
Add `--notify` to send eligible proposals to Telegram; a running worker or
`listen` command is needed to process their buttons. To use only approvals:

```bash
uv run python -m ai_workflow.main listen
uv run python -m ai_workflow.main propose --bot-id <existing-bot-uuid> --stop-loss 2.5
```

Omitted proposal fields retain their current values. Stop the background job
before running a foreground worker or standalone listener. Other apps can send
messages with this Telegram bot, but must not also receive updates. Startup
refuses an existing webhook rather than deleting another integration.

## What the AI receives

The compact snapshot includes all four candle timeframes, ATR 7/14/28, Bollinger
bands, RSI, MACD, moving averages and EMAs, candle ranges, swing structure and
macro/micro direction/oscillation. The regime calculation matches binquant's
96-bar path-efficiency calculation. Published pybinbot indicator functions are
used directly; the workflow does not import binquant.

It also includes symbol/contract metadata (funding, open interest, fees and
volume when supplied), live exchange position, stored bot protection, multiplier-
aware position risk, CVD buy/sell notionals and imbalance over 15m/1h/3h/12h,
coverage, stale/partial/gap information, market CVD, breadth, book depth and
imbalance within 10/25/50 bps, spread, exit liquidity relative to position size,
and recent taker buying/selling pressure. Missing values remain unavailable.

Core stale or missing inputs cause HOLD before a model request. Optional missing
context is disclosed. The current order book and tape are point-in-time samples.
Position notional uses actual exchange contracts and the contract multiplier;
leverage is not applied to PnL or stop-loss risk.

`prompt.md` lets Codex choose ATR, Bollinger bands, structure, flow or combinations
for each asset/regime. Range-derived formulas are only a baseline. The previous
decision is supplied so the model can explain meaningful changes. The response
must match `response.schema.json`. A significant change of at least 0.25 points
is required. New proposals require a snapshot no older than three minutes.

Codex runs with production credentials excluded from its environment, in a
read-only context with user plugins, MCP configuration, shell tools and other
unneeded tools disabled. Only the prepared snapshot is supplied. A failed,
invalid or timed-out assessment keeps the existing parameters. The model never
calls a trading endpoint. Timeout/cancellation terminates its process group.

## Approval and execution

Telegram shows only changed fields, old/new values, the requested
`/bots/futures/new/<symbol>` link, and Approve/Deny. This URL opens the new-bot
page; execution always targets the stored existing UUID. Status acknowledgments
are sent as replies after execution. A bold symbol heading and new values make
the proposal easy to spot. Approve is green and Deny is red, with check/cross
icons for clients that display colors differently.

Proposals expire 15 minutes after successful Telegram delivery. An independent
expiry task cancels unanswered proposals and removes their buttons, including
while an assessment is running. Late clicks cannot execute. Pending proposals
wait for their full response window; the next scheduled assessment after expiry
generates a fresh proposal from fresh data if an update is still warranted.
Expired proposals do not trigger a denial cooldown. Identical denied proposals
are not repeated for one hour.

The configured Telegram user, chat and exact message must match. Only active
`terminal` bots with `dynamic_trailing=False`, a filled entry, existing orders
and no pending sizing order can be updated. Other active futures bots can be
assessed and recorded without taking over their strategy.

Approval reloads the current bot and verifies the original values still match,
then uses the dashboard's flow: PUT the latest bot with approved changes, recheck,
POST `/bot/activate/<uuid>`, then fetch and confirm. The existing manual-update
semantics reset an armed trail before recalculating protection. Streaming still
runs protective exits and lifecycle behavior.

These are separate HTTP operations, as in the terminal. They are not an atomic
transaction. Timed-out or interrupted writes are never automatically retried;
inspect the bot before creating a fresh proposal. An interrupted `applying`
proposal blocks new proposals for that bot until its outcome is inspected.

## Files and inspection

Everything owned by this job stays under `ai_workflow/`:

- `state.sqlite3`: proposals and assessments, with seven days of market evidence.
- `worker.log`: background worker logs.
- `worker.plist`: local macOS job definition, containing paths but no credentials.
- `listener.lock`: process ownership lock.
- `runtime/`: temporary Codex files, removed after each assessment.

Runtime files and local `.env` are ignored by Git. To inspect decisions:

```bash
sqlite3 ai_workflow/state.sqlite3 \
  'SELECT bot_id, datetime(recorded_at, "unixepoch"), decision FROM assessments ORDER BY id DESC LIMIT 10;'
```

The original standalone read-only analyzer is retained at `analysis.py` for its
baseline calculations and diagnostics; the recurring AI workflow uses production
HTTP reads through `ProductionApi` instead of its legacy exchange-fetching CLI.
