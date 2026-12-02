---
name: exit-params
description: Start, inspect or stop the local Codex exit-parameter workflow, or assess active KuCoin futures bots once. It fetches fresh production context and sends proposed stop_loss, trailing_profit and trailing_deviation changes to Telegram for human approval.
---

# Exit parameter workflow

Run from the binbot repository root. All runtime code, prompts, schema, SQLite,
logs and background-job files live in `ai_workflow/`. Claude may trigger the job;
recurring AI assessments use the user's logged-in Codex CLI.

## Choose the requested operation

- `/exit-params` without a symbol, or an explicit request to start monitoring:
  `uv run python -m ai_workflow.main start`
- One-time advice for a symbol:
  `uv run python -m ai_workflow.main once --symbol SYMBOL`
- Inspect the job and proposals:
  `uv run python -m ai_workflow.main status`
- An explicit stop request:
  `uv run python -m ai_workflow.main stop`

`start` is idempotent. The macOS worker runs independently of this chat,
assesses immediately and then on UTC quarter-hours. It monitors all active KuCoin
USDT futures bots. The computer must remain awake and online. On other platforms,
use `uv run python -m ai_workflow.main run` in a supervised foreground process.

A one-time assessment records evidence and decisions locally without Telegram
messages. Add `--notify` only when the user requests Telegram proposals. Inspect
`ai_workflow/state.sqlite3` assessments for the actual decision and summarize its
values, methods, reasons and missing evidence; never infer a successful update
from a proposal or a model response.

## Production and approval boundaries

Use the existing production env files and `BINBOT_TERMINAL_API_BASE_URL` /
`BINBOT_TERMINAL_API_TOKEN`. Never print credentials or pass them to Codex. See
[configuration and operation](../../../ai_workflow/README.md) when needed.

The production API must include `GET /charts/futures-market`. If startup reports
that endpoint is missing, explain that the API changes need deployment. Do not
silently fetch substitute local data or launch a worker that cannot assess.

The model can choose ATR, Bollinger bands, structure, CVD or combinations. Its
policy is [prompt.md](../../../ai_workflow/prompt.md); fixed range multiples are
only baseline evidence. Prefer relevant confirmed swing structure for stop
placement: above a prior swing high for shorts, below a prior swing low for
longs, with an asset-appropriate volatility buffer so normal countertrend
bounces have room. Assess those swings against the broader trend rather than
automatically tightening to the latest micro swing. The prompt defines price-to-
percentage conversion, required evidence and existing-protection constraints.
After substantial gains (for example a 6-8% favorable price move), consider
tightening trailing profit and deviation together to preserve profit. Prefer
more aggressive tightening in high/rising volatility and moderate tightening
in low volatility, bounded by actual candle swings and existing armed protection.
Missing or stale core data keeps existing parameters.

Only an authorized Telegram Approve callback permits an update, for the exact
persisted proposal. Do not directly apply a recommendation from this chat. Deny,
expiry and superseded messages cannot apply. Only active `terminal` bots with
`dynamic_trailing=False` and no pending sizing order can be updated. Other
strategies remain under streaming's control.

Approval uses the terminal's existing Update deal flow, including its armed-trail
reset. Streaming continues managing exchange orders and protective exits. Report
failed or uncertain writes for inspection; do not retry them automatically.
