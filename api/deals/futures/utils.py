"""Stateless helpers for futures order execution and entry pricing.

Functions here take everything they need as arguments; nothing reads deal or
bot-execution instance state.
"""

from time import time

from pybinbot import BotModel, EntryMode, Position

from api.tools.price_grid import to_decimal

ENTRY_ATR_WINDOW = 14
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


def stop_loss_base_price(bot: BotModel) -> float:
    """
    Price that the budgeted `stop_loss` percent is measured from.

    A planned immediate entry measures it from `entry_price`, so the stop
    stays at the planned invalidation whatever the fill and `stop_loss` keeps
    its budget meaning. A fill already beyond that invalidation, conditional
    entries and unplanned bots measure it from the fill.
    """
    fill_price = bot.deal.opening_price
    invalidation_price = planned_invalidation_price(bot)
    if (
        bot.entry_price
        and invalidation_price is not None
        and (
            fill_price <= 0
            or (fill_price - invalidation_price) * position_direction(bot.position) > 0
        )
    ):
        return bot.entry_price
    return fill_price


def trailing_armed(bot: BotModel) -> bool:
    """True when `deal.stop_loss_price` is the trailing stop.

    A budgeted stop loss is always on the loss side of the fill (see
    `stop_loss_base_price`) and a trail only arms in profit, so the side of
    the fill that the stop is on tells them apart.
    """
    deal = bot.deal
    if deal.opening_price <= 0 or deal.stop_loss_price <= 0:
        return False
    profit = (deal.stop_loss_price - deal.opening_price) * position_direction(
        bot.position
    )
    return profit > 0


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
