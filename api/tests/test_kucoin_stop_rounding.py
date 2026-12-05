import types
from typing import Any, cast

import pytest
from pybinbot import BotModel, DealModel, Position, Status

from api.exchange_apis.kucoin.deals.margin_deal import MarginDeal
from api.exchange_apis.kucoin.futures.order_execution import round_stop_to_tick
from api.tests.test_kucoin_futures_stop_loss import _make_lifecycle
from streaming.lifecycle import Lifecycle, calculate_trailing_stop_price


@pytest.mark.parametrize(
    "price,direction,expected",
    [
        # A long's stop sits below price: rounding down keeps the full distance.
        (1.23456789, 1, 1.2345),
        # A short's stop sits above price: rounding up keeps the full distance.
        (1.23456789, -1, 1.2346),
        # Prices already on the tick never move.
        (1.2345, 1, 1.2345),
        (1.2345, -1, 1.2345),
    ],
)
def test_stops_round_away_from_the_market_onto_the_tick(price, direction, expected):
    assert round_stop_to_tick(price, direction, 0.0001) == expected


def test_long_stop_below_one_tick_has_no_valid_price():
    assert round_stop_to_tick(0.00004, 1, 0.0001) == 0.0
    assert round_stop_to_tick(0.0, -1, 0.0001) == 0.0


@pytest.mark.parametrize(
    "position,expected",
    [
        # 1.23457 × 1.02 = 1.2592614 -> up to 1.25927 for a short.
        (Position.short, 1.25927),
        # 1.23457 × 0.98 = 1.2098786 -> down to 1.20987 for a long.
        (Position.long, 1.20987),
    ],
)
def test_initial_futures_stop_is_never_tighter_than_configured(position, expected):
    deal = _make_lifecycle(stop_loss=2.0, stop_loss_price=0.0, position=position)
    deal.execution.active_bot.trailing = False
    deal.execution.active_bot.deal.opening_price = 1.23457
    deal.execution.price_precision = 5
    deal.execution.kucoin_symbol_data.tick_size = 0.00001
    deal.klines = None

    Lifecycle.exit(deal, 1.23457)

    assert deal.execution.active_bot.deal.stop_loss_price == expected


@pytest.mark.parametrize("direction,expected", [(-1, 1.0235), (1, 0.9765)])
def test_trailing_stop_rounds_away_from_the_market(direction, expected):
    # 1.0 × (1 ± 2.3456%) = 1.023456 / 0.976544.
    stop = calculate_trailing_stop_price(
        current_price=1.0,
        opening_price=0.5 if direction > 0 else 2.0,
        trailing_deviation=2.3456,
        direction=direction,
        tick_size=0.0001,
        floor_at_entry=False,
    )
    assert stop == expected


@pytest.mark.parametrize("direction", [1, -1])
def test_breakeven_trailing_stop_stays_exactly_at_entry(direction):
    # The deviation would cross entry, so the stop is held at the entry price.
    stop = calculate_trailing_stop_price(
        current_price=1.25 if direction > 0 else 1.22,
        opening_price=1.2345,
        trailing_deviation=5,
        direction=direction,
        tick_size=0.0001,
        floor_at_entry=True,
    )
    assert stop == 1.2345


def test_recovery_trailing_values_on_the_grid_are_not_bumped():
    lifecycle = _make_lifecycle()
    source = lifecycle.execution.active_bot.model_copy(
        update={"trailing_profit": 1.1, "trailing_deviation": 0.55}
    )

    trailing_profit, _ = lifecycle._recovery_trailing_params(source, 1.0)

    # ceil(1.1 * 100) / 100 returned 1.11 because 1.1 * 100 is 110.00000000000001.
    assert trailing_profit == 1.1


def _margin_short(**deal_fields: float) -> Any:
    deal = cast(Any, MarginDeal.__new__(MarginDeal))
    deal.price_precision = 5
    deal.controller = types.SimpleNamespace(save=lambda bot: bot)
    deal.active_bot = BotModel(
        pair="SOLUSDT",
        position=Position.short,
        stop_loss=2.0,
        trailing=True,
        trailing_profit=3.0,
        trailing_deviation=1.5,
        status=Status.active,
        deal=DealModel(opening_price=1.23457, **deal_fields),
    )
    return deal


def test_margin_short_stops_round_up_onto_the_tick():
    deal = _margin_short()
    deal.short_open_deal_trailing_parameters()
    # 1.23457 × 1.02 = 1.2592614 -> 1.25927.
    assert deal.active_bot.deal.stop_loss_price == 1.25927

    deal = _margin_short()
    deal.short_update_deal_trailing_parameters()
    assert deal.active_bot.deal.stop_loss_price == 1.25927
    # 1.23457 × 1.015 = 1.25308855 -> 1.25309.
    assert deal.active_bot.deal.trailing_stop_loss_price == 1.25309
