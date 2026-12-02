# Code Practices

This repository favors direct, explicit code over thin indirection.

## Workspace Map

This VS Code workspace spans several connected projects. When discussing or changing code, keep the project boundary clear:

- `~/binbot/api` is the **binbot FastAPI app**. It owns the API, database models, CRUD layer, exchange integrations, and backend trading execution behavior.
- `~/binbot/terminal` is the **binbot React dashboard app**. It is the operational UI for bots, symbols, account state, and API-driven workflows.
- `~/binquant` is the **crypto analytics, bot update, and signal system**. It produces and analyzes strategy signals, live bot updates, and performance context that can feed into binbot workflows.
- `pybinbot` is the **shared PyPI module** used by both `~/binquant` and `~/binbot/api`. Shared models, clients, and reusable domain modules belong here when they genuinely need to be consumed by both projects.
- `~/binbot.in` is the **brochure site**, a Next.js app for the public-facing website rather than the trading operations product.

These projects are interconnected, and Codex conversations often refer across them. Prefer naming the project or path explicitly when a change crosses boundaries, especially when touching shared contracts between `binbot/api`, `binbot/terminal`, `binquant`, and `pybinbot`.

## Agent Skills

Shared skills live in `.agents/skills/<name>/` (a `SKILL.md` plus optional scripts). `.claude/skills/<name>` is a symlink to the same folder, so Claude and Codex or other GPT agents read one copy. Edit only the `.agents/skills` copy.

- `exit-params`: start the local Codex exit-parameter worker with `uv run python -m ai_workflow.main start`, or request one assessment with `once --symbol SYMBOL`. All runtime files live in `ai_workflow/`. Fetch fresh production context; only the configured Telegram approver can authorize the exact proposed update through the terminal's existing Update deal flow. Other strategies remain owned by streaming.

## Shared pybinbot Dependency

- Consume pybinbot through published PyPI releases. Do not replace the dependency with a local path, editable checkout, or Git source override.
- When a fix requires changes to pybinbot, remind the user to publish an updated pybinbot PyPI release first, then upgrade the consuming project's dependency and lockfile to that release.
- Keep the declared minimum version aligned with the release containing the required shared functionality; do not hide missing enum members or model fields with type ignores or runtime patches.

## Function Shape

- When making technical decisions, do not give much weight to development cost.
- Do not add wrapper methods whose only job is to pass instance state into another method.
- Prefer one clearly named function with explicit parameters over a public method that delegates to a private method with the real logic.
- If a helper is needed, it should remove meaningful duplication or isolate a distinct concept, not just rename the same operation.
- Avoid functions that return another function unless the returned callable is the actual domain concept being modeled.
- Keep method names aligned with what callers want to do. For example, `calculate_contracts(balance, price)` should calculate contracts directly.

## Imports

- Prefer specific imports for the functions, classes, or constants being used, such as `from databases.utils import get_db_session`, over importing broader modules when only a few names are needed.

## Terminal Animations

- `terminal/` is an internal operational tool. Always use the full animations; do not add reduced-motion handling or accessibility preference options for animations.
- Set Motion's `MotionConfig` to `reducedMotion="never"`. Do not use `useReducedMotion`, `prefers-reduced-motion` checks, or conditional animation suppression in the terminal app.

## Trading Logic

- For KuCoin futures bots, `fiat_order_size` is the **initial margin** the bot commits (margin-spend interpretation), not the risk-at-stop. `KucoinPositionDeal.calculate_contracts(balance, price)` is `balance * active_bot.futures_leverage / (price * multiplier)`; `contracts_to_fiat_order_size` is its inverse. `notional = fiat_order_size * futures_leverage`.
- Futures bot leverage lives on `BotBase.futures_leverage` / `BotTable.futures_leverage`, bounded `[1, 5]`. An explicit signal value overrides the symbol; when omitted, resolve `symbol.futures_leverage` and persist it on creation. Use the bot's persisted leverage for sizing, affordability, orders, and recovery bots. Symbol leverage also remains for grid ladders and legacy migration backfill. Only binquant's `top_gainer_short` chooses leverage from its signal score.
- `base_order` clamps via `min(margin_sized_contracts, max_contracts_for_margin(available_balance, price))` and re-validates with `required_margin_for_contracts` before sending the order to KuCoin. Anything that places futures orders must keep going through `required_margin_for_contracts` so the affordability check stays exchange-truthful.
- Percent fields stored as values like `6.5` must be converted to ratios with `/ 100` before arithmetic.
- Do not apply leverage to PnL or risk-at-stop calculations. Leverage affects margin requirements, not the price move loss for a position.
- Keep exchange-specific assumptions near the exchange implementation and cover them with focused tests.

## Model Fields

- Trust Pydantic model defaults and types for fields such as `active_bot.*` and `active_bot.deal.*`.
- Do not add fallback expressions like `self.active_bot.deal.stop_loss_price or 0` when the model already defines `0` as the default.
- Do not wrap model fields in casts like `float(...)` when the Pydantic model already validates the field as a float.
- Use validated bot fields directly in trading arithmetic and comparisons, for example `self.active_bot.deal.trailing_stop_loss_price`, `self.active_bot.deal.opening_price`, `self.active_bot.stop_loss`, and `self.active_bot.trailing_profit`.
- Do not write patterns such as `float(self.active_bot.deal.trailing_stop_loss_price or 0)`, `float(self.active_bot.stop_loss)`, or `int(self.active_bot.deal.opening_timestamp)` for validated Pydantic model fields.
- Add explicit fallbacks or casts only at real trust boundaries, such as raw exchange payloads, database rows before validation, or optional third-party values.

## Database Migrations

- Every Alembic migration must be idempotent and safe to replay against a database whose physical schema may already contain some or all of the intended changes.
- When adding a field, inspect the target table first and add the column only when it does not already exist. Apply the same existence checks to tables, indexes, constraints, and other schema objects before creating or dropping them.
- A field migration must tolerate the column already existing while its Alembic revision marker is missing, and must still perform any required data backfill.
- Never delete or collapse multiple rows from `alembic_version` merely because more than one row exists. Multiple rows can represent legitimate branch heads; let Alembic resolve and merge them.
- Add a focused regression test showing that each migration can run against both the pre-migration schema and an already-migrated or partially migrated schema.

## Tests

- Do not use the `no-mistakes` pipeline unless the user explicitly requests it. Run the repository's formatting, tests, lint, type checks, and builds directly, then commit and push when authorized.
- Do not add tests whose only purpose is to assert that a removed feature, element, option, or behavior is absent. Remove obsolete tests when removing features; test the supported behavior instead. This does not prohibit negative tests for supported validation rules or failure cases.
- Add small regression tests for sizing, rounding, stop placement, and reversal logic whenever those calculations change.
- Prefer tests that name the business rule being protected, especially for trading risk behavior.
- Run `make format` from the repo root to check formatting, linting, and mypy across all services (api/, streaming/, cronjobs/).
- Run `make test` from the repo root to run the api test suite. Use `make test-streaming` and `make test-cronjobs` for entry-point smoke tests.
