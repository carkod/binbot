---
name: exit-params
description: Recommend stop_loss, trailing_profit and trailing_deviation for a KuCoin futures symbol, as binbot streaming would use them, and say whether to leave an existing bot's values alone. Use when the user gives a symbol (for example "RIVERUSDTM") and asks for exit parameters, stop loss, trailing settings, or whether to update a bot's parameters.
---

# Exit parameters for one symbol

Works with any agent that reads SKILL.md folders (Claude Code, Codex, other GPT agents).

Input: a KuCoin futures symbol (for example `RIVERUSDTM`). Optional: position (`short` or `long`), a bot ID, a notional in USDT.

This skill is read-only. Never call a write endpoint on binbot or KuCoin. Give the user the numbers. The user applies them.

## Step 1 - Run the script

Run from the repository root:

```bash
python3 -I .agents/skills/exit-params/analyze.py SYMBOL [--position short|long] [--bot-id UUID] [--notional USDT]
```

The script uses only the Python standard library (Python 3.10 or later). It prints one JSON object.

- Without `--bot-id`, the script uses the newest bot for that pair from the last 7 days. It takes position and size from that bot.
- Without a bot, it assumes `short` and 20 USDT. Say so in the answer.
- Reuse the live-analysis credentials: `BINBOT_TERMINAL_API_BASE_URL` and `BINBOT_TERMINAL_API_TOKEN`. The older names `BINBOT_API_BASE` and `BINBOT_API_TOKEN` also work and take precedence within each source.
- Configuration loads `~/binquant/.env`, then `~/binquant/.env.local`, then the binbot repository's `.env` (`~/binbot/.env` here). Later sources override earlier credentials; shell environment variables take final precedence. Unrelated app settings such as `BACKEND_DOMAIN` do not override the terminal API URL.
- Set `BINBOT_ENV_FILE` to select a single file instead of the default files; `~` is supported. Never print credentials or tokens, or write them to disk.
- KuCoin endpoints are public. Only the binbot calls (bot lookup, CVD) need the token. If the URL or token is missing, stop and tell the user.
- The script pages KuCoin klines in windows below the 200-bar cap. A single request returns the OLDEST bars, not the latest. Do not replace the paging.

## Step 2 - Read the output

| Field | Meaning |
|---|---|
| `market.range_median_6h` | Median 15m high-low range (percent) over the last 6 hours. This sets the scale. |
| `market.regime_ratio_6h_vs_7d` | 6h median divided by 7-day median. Above 2 or below 0.5 = unusual regime. |
| `rule_values` | Values from the rules below. |
| `structure` | Fractal structure on the last 40 completed 15m bars, relative to the position. |
| `flow` | CVD taker imbalance over 15m, 1h, 3h, 12h. The 1h value sets the label. |
| `book` | Spread and USDT depth within 10, 25 and 50 bps. |
| `trades` | Last 100 market trades: buy share, average and largest trade. |
| `decision` | `HOLD`, `RESIZE`, `TIGHTEN`, `FREEZE`, `PRE-ENTRY` or `NEW`. |

## Step 3 - Rules for the values

Let `m` = the median 15m range over the last 6 hours.

| Field | Rule | Bounds |
|---|---|---|
| `stop_loss` | 0.8 x m | 1.5 to 6.5 |
| `trailing_profit` | 1.0 x m | 2.0 to 6.0 |
| `trailing_deviation` | 0.6 x m | at least 1.0, and at most `trailing_profit` - 1.0 |

Round to 0.5. The upper bounds equal the recovery caps in `streaming/lifecycle.py`.

Why these multiples:
- A stop smaller than one typical candle range gets hit by noise.
- `trailing_profit` is the profit at which the trail starts. With dynamic position sizing it is also the step at which the bot adds `position_size_pct` more contracts. Make it a real move.
- `trailing_profit` minus `trailing_deviation` is the profit locked when the trail first places. Keep it at least 1 point. This covers the 0.12% round-trip fees and the spread.
- Leverage does not change these percentages. Loss at the stop in USDT is `notional x stop_loss / 100`.

## Step 4 - When NOT to update an existing bot

Leave the values alone (`HOLD`) when all of these are true:

1. Each existing value is within 25% of its rule value.
2. Structure is not `adverse` and flow is not `adverse`.
3. The bot has no pending `position_size_order`.

Also leave the values alone when:

- The change is smaller than 0.25 points. Each update replaces the exchange stop. Streaming limits this with drift, minimum-move and cooldown checks, so do not add churn.
- Data is missing: CVD `stale`, no klines, or a failed API call. Do not guess. Keep the current values.
- The bot is `completed` or `closed`.

Never widen the stop on a bot that is losing or armed:
- If `trailing_stop_loss_price` is not 0, trailing is armed. Change values only to tighten.
- If structure or flow is `adverse`, change values only to tighten (`TIGHTEN`).

`FREEZE`: do not change anything while a dynamic-sizing order is pending. Wait until it settles.

`PRE-ENTRY`: the bot has no position yet. Give the rule values. Also check the entry price against the day high and low. If the entry sits just above support (short) or below resistance (long), say so.

## Step 5 - Momentum and structure

"Favorable" and "adverse" are relative to the position.

- `LowerHighPattern` (binquant `shared/lower_high_pattern.py`) is a bearish pattern. It is an entry signal for a short.
  - For a SHORT it means momentum is on your side. It is a reason NOT to tighten.
  - For a LONG it means momentum fades. It is a reason to tighten.
- The mirror for a short is a higher low (`confirmed_higher_low` in binquant `shared/higher_low.py`). A confirmed higher low on a short is a reason to tighten.
- The real `LowerHighPattern` needs 40 completed bars, a 5% drop between peaks, and a negative regression slope over 10 hours. It is slow and rare. The script uses the same fractal rule (wing 2) and window without those two gates. It fires earlier. Treat it as a hold gate, not as a precise signal.
- Use structure and flow together. If only one of them is adverse, label `TIGHTEN` and say which one.

## Step 6 - Report

Reply in short sentences. Do not call any write endpoint. Include:
1. The values to use (or "leave as is") and the verdict.
2. The max loss at the stop in USDT.
3. The 3 to 5 numbers that drove the decision (median range, structure, 1h flow, spread, depth).
4. Every item in `warnings`.
5. A statement of what the data cannot tell you. The book and trade tape are single snapshots. CVD has history but may be partial.

## Boundaries and cautions

- `DefaultLifecycleStrategy` (`streaming/strategies/default.py`) clamps `trailing_profit` to 0.6-3.5 and `trailing_deviation` to 0.4-2.5 when `bot.dynamic_trailing` is True. Then it rewrites the values from Bollinger spreads. If the bot has `dynamic_trailing` True, tell the user that streaming will override values above those caps.
- Bots with `dynamic_trailing` False get no automatic parameter updates from the default strategy. The user's values stay as set.
- This skill advises. It does not place or change orders, and it is not a replacement for the streaming worker. The worker reacts to every price tick, holds exchange state, and retries safely. This skill gives a point-in-time answer.
- `top_gainer_short` has its own rules: stop loss capped at 2.5, and a swing-based trailing stop. Do not give values for that strategy without reading `streaming/strategies/top_gainer_short.py`.
- Streaming cannot import binquant. To use `LowerHighPattern` or `confirmed_higher_low` in streaming, move the code to pybinbot, publish a PyPI release, then bump the dependency (see AGENTS.md).
- The rule values are a starting point. They come from candle ranges, not from a backtest.
