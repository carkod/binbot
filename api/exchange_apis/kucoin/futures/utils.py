"""Stateless helpers for KuCoin futures order execution and entry pricing.

Functions here take everything they need as arguments; nothing reads deal or
bot-execution instance state.
"""

from time import time

from kucoin_universal_sdk.model.common import RestError
from pybinbot import BotModel, EntryMode, Position

from api.tools.price_grid import floor_decimal, to_decimal

ENTRY_ATR_WINDOW = 14
# Precision of a stop_loss percent re-anchored to a planned invalidation.
STOP_LOSS_PCT_PLACES = 10
TRAILING_STOP_REFRESH_MIN_IMPROVEMENT_RATIO = 0.002
TRAILING_STOP_REPLACE_COOLDOWN_MS = 5 * 60 * 1000


def closed_candle_atr(completed_candles: list) -> float | None:
    """Average true range of the last ENTRY_ATR_WINDOW completed candles."""
    if len(completed_candles) < ENTRY_ATR_WINDOW + 1:
        return None

    candles = completed_candles[-(ENTRY_ATR_WINDOW + 1) :]
    true_ranges: list[float] = []
    for index in range(1, len(candles)):
        previous_close = float(candles[index - 1][4])
        high = float(candles[index][2])
        low = float(candles[index][3])
        true_ranges.append(
            max(
                high - low,
                abs(high - previous_close),
                abs(low - previous_close),
            )
        )

    if len(true_ranges) < ENTRY_ATR_WINDOW:
        return None
    return sum(true_ranges[-ENTRY_ATR_WINDOW:]) / ENTRY_ATR_WINDOW


def normalize_entry_klines(klines: list) -> list:
    """Normalize KuCoin UI candles to timestamp/open/high/low/close order."""
    normalized_klines = []
    for candle in klines:
        if len(candle) < 5:
            normalized_klines.append(candle)
            continue

        try:
            open_price = float(candle[1])
            standard_high = float(candle[2])
            standard_low = float(candle[3])
            standard_close = float(candle[4])
            dashboard_close = float(candle[2])
            dashboard_high = float(candle[3])
            dashboard_low = float(candle[4])
        except TypeError, ValueError:
            normalized_klines.append(candle)
            continue

        standard_ohlc_is_valid = standard_high >= max(
            open_price, standard_close
        ) and standard_low <= min(open_price, standard_close)
        dashboard_ohlc_is_valid = dashboard_high >= max(
            open_price, dashboard_close
        ) and dashboard_low <= min(open_price, dashboard_close)
        if not standard_ohlc_is_valid and dashboard_ohlc_is_valid:
            normalized_klines.append(
                [
                    candle[0],
                    candle[1],
                    candle[3],
                    candle[4],
                    candle[2],
                    *candle[5:],
                ]
            )
        else:
            normalized_klines.append(candle)

    return normalized_klines


def position_direction(position: Position) -> int:
    """1 for a long, -1 for a short."""
    return -1 if position == Position.short else 1


def planned_invalidation_price(bot: BotModel) -> float | None:
    """
    Invalidation level of an immediate entry planned at an explicit price.

    The planner sends `entry_price` and a `stop_loss` percent measured from
    it, so together they name the price at which the trade idea is wrong.
    Conditional entries keep their stop as a percent of the fill.
    """
    if (
        bot.entry_mode != EntryMode.immediate
        or not bot.entry_price
        or bot.stop_loss <= 0
    ):
        return None
    return float(
        to_decimal(bot.entry_price)
        * (1 - position_direction(bot.position) * to_decimal(bot.stop_loss) / 100)
    )


def anchor_stop_loss_to_planned_invalidation(bot: BotModel, fill_price: float) -> None:
    """
    Re-express `stop_loss` as a percent of the real fill so the stop stays
    at the planned invalidation price, not at a level that moved with the fill.

    Call once, on the first entry fill: afterwards `stop_loss` is relative to
    `deal.opening_price`, like every other bot.
    """
    invalidation_price = planned_invalidation_price(bot)
    if invalidation_price is None or fill_price <= 0:
        return

    # Floor in Decimal: protective_stop_price() then rounds away from the
    # market onto the tick grid, landing on the invalidation rather than a
    # tick beyond it through float error.
    fill = to_decimal(fill_price)
    stop_loss_pct = float(
        floor_decimal(
            (fill - to_decimal(invalidation_price))
            * position_direction(bot.position)
            / fill
            * 100,
            STOP_LOSS_PCT_PLACES,
        )
    )
    if stop_loss_pct <= 0:
        bot.add_log(
            f"Entry filled at {fill_price:.8g}, beyond the planned invalidation "
            f"{invalidation_price:.8g}; keeping stop_loss "
            f"{bot.stop_loss:.2f}% from the fill."
        )
        return

    bot.add_log(
        f"Stop loss re-anchored to planned invalidation {invalidation_price:.8g}: "
        f"planned_entry={bot.entry_price:.8g}, fill={fill_price:.8g}, "
        f"stop_loss {bot.stop_loss:.2f}% -> {stop_loss_pct:.4f}%."
    )
    bot.stop_loss = stop_loss_pct


def trailing_stop_replace_on_cooldown(last_replace_ts_ms: int | None) -> bool:
    """The trailing stop was replaced too recently to replace it again."""
    if not last_replace_ts_ms or last_replace_ts_ms <= 0:
        return False

    now_ms = int(time() * 1000)
    return now_ms - last_replace_ts_ms < TRAILING_STOP_REPLACE_COOLDOWN_MS


def should_refresh_trailing_stop_loss(
    current_stop_price: float,
    new_stop_price: float,
    direction: int,
    last_replace_ts_ms: int | None = None,
) -> bool:
    """The new trailing stop is a material improvement and off cooldown."""
    if new_stop_price <= 0:
        return False

    if trailing_stop_replace_on_cooldown(last_replace_ts_ms):
        return False

    if current_stop_price <= 0:
        return True

    improvement = (new_stop_price - current_stop_price) * direction
    if improvement <= 0:
        return False

    min_improvement = (
        abs(current_stop_price) * TRAILING_STOP_REFRESH_MIN_IMPROVEMENT_RATIO
    )
    return improvement >= min_improvement


def is_order_not_found(exc: RestError) -> bool:
    """KuCoin reports an unknown or purged order id with code 100001."""
    return str(exc.response.code) == "100001" and any(
        phrase in str(exc.response.message).lower()
        for phrase in (
            "order not found",
            "order not exist",
            "order does not exist",
            "getorder.ordernotexist",
        )
    )
