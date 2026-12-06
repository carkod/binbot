"""Exact stop and percentage arithmetic on the exchange grid.

Floats cannot hold most decimal prices exactly: 0.14 + 0.14 * 0.05 is
0.14700000000000002, which a ceiling then moves a whole tick to 0.1471. These
helpers take the original inputs, calculate in Decimal, round once in the stated
direction, and return a float only at the end.
"""

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal


def to_decimal(value: float | str | Decimal) -> Decimal:
    """Decimal of the number as written, not of its binary expansion."""
    return value if isinstance(value, Decimal) else Decimal(str(value))


def protective_stop_price(
    anchor: float,
    distance_pct: float,
    direction: int,
    tick_size: float,
    *,
    floor_at: float | None = None,
) -> float:
    """A protective stop `distance_pct` away from `anchor`, on the tick grid.

    A long (`direction` 1) puts the stop below the anchor and rounds down; a
    short (-1) puts it above and rounds up. Rounding always moves away from the
    market, so the stop is never tighter than configured.

    `floor_at` stops the stop crossing a level: it is the minimum for a long and
    the maximum for a short (for example the entry price, for breakeven).

    Returns 0.0 when no valid stop exists: a long stop that would sit below one
    tick, or at or below zero.
    """
    anchor_d, tick = to_decimal(anchor), to_decimal(tick_size)
    stop = anchor_d - anchor_d * to_decimal(distance_pct) / 100 * direction
    if floor_at is not None:
        limit = to_decimal(floor_at)
        stop = max(stop, limit) if direction > 0 else min(stop, limit)
    if stop <= 0 or tick <= 0:
        return 0.0
    rounding = ROUND_CEILING if direction < 0 else ROUND_FLOOR
    ticks = (stop / tick).to_integral_value(rounding=rounding)
    return float(ticks * tick)


def take_profit_price(
    anchor: float, distance_pct: float, direction: int, tick_size: float
) -> float:
    """The take-profit trigger `distance_pct` beyond `anchor`, on the tick grid.

    A long (`direction` 1) takes profit above the anchor and rounds up; a short
    (-1) below it and rounds down. Rounding moves away from the entry, so the
    take profit never triggers short of the configured percentage.

    Returns 0.0 when no take profit applies: a non-positive anchor, distance or
    tick, or a short target at or below zero.
    """
    anchor_d, tick = to_decimal(anchor), to_decimal(tick_size)
    distance = to_decimal(distance_pct)
    if anchor_d <= 0 or distance <= 0 or tick <= 0:
        return 0.0
    target = anchor_d + anchor_d * distance / 100 * direction
    if target <= 0:
        return 0.0
    rounding = ROUND_CEILING if direction > 0 else ROUND_FLOOR
    ticks = (target / tick).to_integral_value(rounding=rounding)
    return float(ticks * tick) if ticks > 0 else 0.0


def ceil_decimal(value: Decimal, places: int) -> Decimal:
    return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_CEILING)


def floor_decimal(value: Decimal, places: int) -> Decimal:
    return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_FLOOR)
