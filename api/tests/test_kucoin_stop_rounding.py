import types
from typing import Any, cast

import pytest
from pybinbot import BotModel, DealModel, Position, Status

from api.exchange_apis.kucoin.deals.margin_deal import MarginDeal
from api.tools.price_grid import protective_stop_price, take_profit_price
from api.tests.test_kucoin_futures_stop_loss import _make_lifecycle
from streaming.lifecycle import Lifecycle, calculate_trailing_stop_price


@pytest.mark.parametrize(
    "anchor,pct,direction,expected",
    [
        # Long: the stop sits below the anchor and rounds down, away from market.
        (1.2346, 2.0, 1, 1.2099),  # 1.209908 -> 1.2099
        (1.0, 2.3456, 1, 0.9765),  # 0.976544 -> 0.9765
        # Short: above the anchor, rounds up.
        (1.2346, 2.0, -1, 1.2593),  # 1.259292 -> 1.2593
        (1.0, 2.3456, -1, 1.0235),  # 1.023456 -> 1.0235
    ],
)
def test_stops_round_away_from_the_market_onto_the_tick(
    anchor, pct, direction, expected
):
    assert protective_stop_price(anchor, pct, direction, 0.0001) == expected


@pytest.mark.parametrize(
    "anchor,pct,direction,expected",
    [
        # 0.14 + 0.14 * 5% is 0.14700000000000002 as a float; the exact stop is
        # 0.1470, already on the tick, so it must not move up to 0.1471.
        (0.14, 5.0, -1, 0.147),
        (0.14, 5.0, 1, 0.133),
        (100.0, 3.0, -1, 103.0),
        (0.0123, 7.5, 1, 0.0113),  # 0.01137750 -> down
    ],
)
def test_an_exactly_aligned_stop_is_not_moved_by_float_error(
    anchor, pct, direction, expected
):
    assert protective_stop_price(anchor, pct, direction, 0.0001) == expected


def test_a_long_stop_below_one_tick_has_no_valid_price():
    assert protective_stop_price(0.00004, 1.0, 1, 0.0001) == 0.0
    assert protective_stop_price(1.0, 150.0, 1, 0.0001) == 0.0


def test_a_breakeven_floor_holds_the_stop_exactly_at_entry():
    # 5% below 1.25 is 1.1875, under the 1.2345 entry: the entry is the floor.
    assert protective_stop_price(1.25, 5, 1, 0.0001, floor_at=1.2345) == 1.2345
    # A short's mirror image: the stop may not rise above entry.
    assert protective_stop_price(1.22, 5, -1, 0.0001, floor_at=1.2345) == 1.2345


def test_a_stop_on_a_non_decimal_tick_lands_on_a_multiple_of_it():
    # Tick 0.05 with 2.34%: 97.66 rounds down to 97.65, 102.34 up to 102.35.
    assert protective_stop_price(100.0, 2.34, 1, 0.05) == 97.65
    assert protective_stop_price(100.0, 2.34, -1, 0.05) == 102.35
    # 2.3% lands exactly on the grid (97.70 and 102.30) and stays there.
    assert protective_stop_price(100.0, 2.3, 1, 0.05) == 97.7
    assert protective_stop_price(100.0, 2.3, -1, 0.05) == 102.3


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
    deal.execution.tick_size = 0.00001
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


def test_margin_short_stop_from_entry_and_percentage_is_exact():
    deal = _margin_short()
    deal.price_precision = 4
    deal.active_bot.deal.opening_price = 0.14
    deal.active_bot.stop_loss = 5.0
    deal.active_bot.trailing_deviation = 5.0

    deal.short_open_deal_trailing_parameters()
    assert deal.active_bot.deal.stop_loss_price == 0.147

    deal.active_bot.deal.stop_loss_price = 0
    deal.short_update_deal_trailing_parameters()
    assert deal.active_bot.deal.stop_loss_price == 0.147
    assert deal.active_bot.deal.trailing_stop_loss_price == 0.147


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


@pytest.mark.parametrize(
    "position,expected", [(Position.short, 0.147), (Position.long, 0.133)]
)
def test_initial_stop_from_entry_and_percentage_is_exact(position, expected):
    """5% of 0.14 is 0.007 exactly; float arithmetic adds 2e-17 on the short side."""
    deal = _make_lifecycle(stop_loss=5.0, stop_loss_price=0.0, position=position)
    deal.execution.active_bot.trailing = False
    deal.execution.active_bot.deal.opening_price = 0.14
    deal.execution.price_precision = 4
    deal.execution.kucoin_symbol_data.tick_size = 0.0001
    deal.execution.tick_size = 0.0001
    deal.klines = None

    Lifecycle.exit(deal, 0.14)

    assert deal.execution.active_bot.deal.stop_loss_price == expected


@pytest.mark.parametrize(
    "position,expected", [(Position.short, 0.147), (Position.long, 0.133)]
)
def test_recomputed_stop_from_entry_and_percentage_is_exact(position, expected):
    deal = _make_lifecycle(stop_loss=5.0, stop_loss_price=0.0, position=position)
    execution = deal.execution
    execution.active_bot.trailing = False
    execution.active_bot.deal.opening_price = 0.14
    execution.price_precision = 4
    execution.kucoin_symbol_data.tick_size = 0.0001
    execution.tick_size = 0.0001

    execution.recompute_derived_prices()

    assert execution.active_bot.deal.stop_loss_price == expected


def test_trailing_stop_from_price_and_deviation_is_exact():
    stop = calculate_trailing_stop_price(
        current_price=0.14,
        opening_price=0.2,
        trailing_deviation=5.0,
        direction=-1,
        tick_size=0.0001,
        floor_at_entry=False,
    )
    assert stop == 0.147


def test_recovery_trailing_percentages_are_exact_when_they_dominate():
    lifecycle = _make_lifecycle()
    source = lifecycle.execution.active_bot.model_copy(
        update={"trailing_profit": 1.0, "trailing_deviation": 0.5}
    )

    trailing_profit, trailing_deviation = lifecycle._recovery_trailing_params(
        source, 4.2
    )

    # 0.9 * 4.2 = 3.78 and 0.45 * 4.2 = 1.89 exactly; as floats they are
    # 3.7800000000000002 and 1.8900000000000001, which a ceiling bumps by 0.01.
    assert trailing_profit == 3.78
    assert trailing_deviation == 1.89


def test_recovery_trailing_percentages_respect_the_cap_and_gap():
    lifecycle = _make_lifecycle()
    source = lifecycle.execution.active_bot.model_copy(
        update={"trailing_profit": 1.0, "trailing_deviation": 0.5}
    )

    trailing_profit, trailing_deviation = lifecycle._recovery_trailing_params(
        source, 20.0
    )

    assert trailing_profit == lifecycle.RECOVERY_TRAILING_PROFIT_CAP_PCT == 6.0
    assert trailing_deviation == 5.65  # capped at profit minus the 0.35 gap


@pytest.mark.parametrize(
    "anchor,pct,direction,tick,expected",
    [
        # 0.14 * 1.05 is 0.14700000000000002 as a float; the exact target 0.147
        # is already on the tick and must not move up to 0.1471.
        (0.14, 5.0, 1, 0.0001, 0.147),
        (0.14, 5.0, -1, 0.0001, 0.133),
        # Off-grid targets round away from the entry: up for a long, down for
        # a short, so the take profit never fires short of the percentage.
        (1.2346, 2.0, 1, 0.0001, 1.2593),  # 1.259292 -> up
        (1.2346, 2.0, -1, 0.0001, 1.2099),  # 1.209908 -> down
        (100.03, 1.5, 1, 0.05, 101.55),  # 101.53045 -> next 0.05 tick
        (100.03, 1.5, -1, 0.05, 98.5),  # 98.52955 -> previous 0.05 tick
    ],
)
def test_take_profit_target_rounds_away_from_the_entry_onto_the_tick(
    anchor, pct, direction, tick, expected
):
    assert take_profit_price(anchor, pct, direction, tick) == expected


@pytest.mark.parametrize(
    "anchor,pct,direction",
    [(100.0, 0, 1), (0.0, 2.0, 1), (100.0, 100.0, -1), (100.0, 150.0, -1)],
)
def test_take_profit_without_a_valid_target_is_disabled(anchor, pct, direction):
    assert take_profit_price(anchor, pct, direction, 0.01) == 0.0


@pytest.mark.parametrize(
    "position,expected", [(Position.long, 102.4), (Position.short, 97.6)]
)
def test_opening_a_deal_stores_its_take_profit_target(position, expected):
    """The terminal shows deal.take_profit_price; it used to stay 0."""
    execution = _make_lifecycle(position=position).execution
    execution.active_bot.take_profit = 2.4

    execution.recompute_derived_prices()

    assert execution.active_bot.deal.take_profit_price == expected


def test_trailing_mode_stores_no_fixed_take_profit_target():
    execution = _make_lifecycle(position=Position.long).execution
    execution.active_bot.take_profit = 2.4
    execution.active_bot.trailing = True

    execution.recompute_derived_prices()

    assert execution.active_bot.deal.take_profit_price == 0
