from types import SimpleNamespace
from unittest.mock import Mock
from typing import Any, cast

import pytest
from kucoin_universal_sdk.model.common import RestError
from pybinbot import (
    BinbotErrors,
    BotModel,
    DealType,
    MarketType,
    OrderBase,
    OrderModel,
    OrderStatus,
    OrderType,
    Position,
    Status,
    StopDirection,
)
from pybinbot.models.deal import ConditionalCloseOrder

from tests.fixtures.contract_spec import kucoin_contract
from api.deals.futures.futures_deal import FuturesPositionDeal
from tests.test_kucoin_futures_stop_loss import (
    _exchange_order,
    _position,
    _stop_order,
)

SYMBOL = "APLDUSDTM"


@pytest.fixture(params=[Position.long, Position.short])
def replacement(request):
    position = request.param
    engine = cast(Any, FuturesPositionDeal.__new__(FuturesPositionDeal))
    engine.active_bot = BotModel(
        pair="APLDUSDTM",
        market_type=MarketType.FUTURES,
        status=Status.active,
        position=position,
        stop_loss=4,
    )
    engine.exchange_symbol = "APLDUSDTM"
    engine.price_precision = 2
    engine.contract_spec = kucoin_contract(0.01)
    engine.tick_size = 0.01
    engine.symbol_info = SimpleNamespace(qty_precision=0)
    # The armed trail (99 long, 101 short) is past the fill, in profit.
    engine.active_bot.deal.opening_price = 110 if position == Position.short else 90
    engine.active_bot.deal.opening_qty = 18
    engine.active_bot.deal.current_position_qty = 18
    old_price = 102 if position == Position.short else 98
    target = 101 if position == Position.short else 99
    engine.active_bot.deal.stop_loss_price = target
    engine.active_bot.deal.conditional_close_order = ConditionalCloseOrder(
        client_oid="old-client",
        requested_qty=18,
        stop_price=old_price,
        order_id="old-stop",
        deal_type=DealType.trailing_profit,
    )
    engine.active_bot.orders = [
        OrderModel(
            order_id="old-stop",
            client_oid="old-client",
            pair="APLDUSDTM",
            order_type="market",
            order_side="buy" if position == Position.short else "sell",
            time_in_force="GTC",
            timestamp=1,
            qty=0,
            price=0,
            requested_qty=18,
            stop_price=old_price,
            status=OrderStatus.NEW,
            deal_type=DealType.trailing_profit,
        )
    ]
    snapshots = []
    engine.controller = Mock()
    engine.controller.save.side_effect = lambda bot: snapshots.append(bot.model_dump())
    live = [
        _stop_order("old-stop", old_price, position=position, size=18, symbol=SYMBOL)
    ]
    api = engine.futures_api = Mock()
    api.get_position.return_value = _position(
        -18 if position == Position.short else 18, symbol=SYMBOL
    )
    api.list_protective_orders.side_effect = lambda symbol: live[:]

    def cancel(symbol, order_ids):
        assert order_ids == ["old-stop"]
        assert snapshots[-1]["deal"]["stop_loss_price"] == target
        live.clear()
        return ["old-stop"]

    api.cancel_protective_orders.side_effect = cancel
    # The detail endpoint temporarily loses the cancelled stop: not found.
    api.get_order.return_value = None
    api.get_order_execution.return_value = (0, 0, 0)

    def place(**kwargs):
        live.append(
            _stop_order(
                "new-stop",
                kwargs["stop_price"],
                position=position,
                size=kwargs["size"],
                symbol=SYMBOL,
            )
        )
        return OrderBase(
            order_id="new-stop",
            pair=kwargs["symbol"],
            order_type="market",
            order_side="buy" if position == Position.short else "sell",
            time_in_force="GTC",
            timestamp=1,
            qty=0,
            price=0,
            status=OrderStatus.NEW,
            deal_type=DealType.trailing_profit,
        )

    api.place_futures_stop_limit_order.side_effect = place
    return engine, api, live, snapshots, target


def test_missing_cancelled_order_preserves_tighter_native_stop_without_recreation_loop(
    replacement,
):
    engine, api, live, snapshots, target = replacement
    engine.place_trailing_stop_loss()

    assert engine.active_bot.orders[0].status == OrderStatus.CANCELED
    assert engine.active_bot.deal.conditional_close_order.order_id == "new-stop"
    assert engine.active_bot.deal.stop_loss_price == target
    submitted = api.place_futures_stop_limit_order.call_args.kwargs
    assert submitted["stop_price"] == target
    assert submitted["size"] == 18
    assert submitted["stop"] == (
        StopDirection.up
        if engine.active_bot.position == Position.short
        else StopDirection.down
    )
    assert submitted["price"] > 0
    api.get_order_execution.assert_called_once_with("old-stop", SYMBOL)

    # Restart with persisted state and repeat after the replacement cooldown.
    # A pending stop's zero executed quantity must not be mistaken for its size.
    engine.active_bot = BotModel.model_validate(snapshots[-1])
    engine.reconcile_trailing_stop_loss(position_qty=18)
    engine.place_trailing_stop_loss()
    api.cancel_protective_orders.assert_called_once()
    api.place_futures_stop_limit_order.assert_called_once()
    assert len(live) == 1


def test_activation_replaces_stop_loss_before_submitting_fixed_take_profit(replacement):
    engine, api, live, snapshots, target = replacement
    bot = engine.active_bot
    bot.trailing = False
    bot.stop_loss = 1
    bot.take_profit = 5
    bot.orders[0].deal_type = DealType.stop_loss
    # The trail never armed, so the exchange order is a plain stop loss.
    bot.deal.opening_price = 100
    bot.deal.stop_loss_price = 0
    bot.deal.conditional_close_order.deal_type = DealType.stop_loss
    bot.orders.append(
        OrderModel(
            order_id="entry",
            pair=bot.pair,
            order_type=OrderType.limit,
            order_side="sell" if bot.position == Position.short else "buy",
            time_in_force="GTC",
            timestamp=1,
            qty=18,
            price=100,
            status=OrderStatus.FILLED,
            deal_type=DealType.base_order,
        )
    )
    submissions = []

    def cancel(symbol, order_ids):
        assert order_ids == ["old-stop"]
        assert snapshots[-1]["deal"]["stop_loss_price"] == target
        live.clear()
        return ["old-stop"]

    api.cancel_protective_orders.side_effect = cancel

    def place(**kwargs):
        submissions.append(kwargs)
        return OrderBase(
            order_id=f"replacement-{len(submissions)}",
            pair=kwargs["symbol"],
            order_type=OrderType.limit,
            order_side=kwargs["side"].value.lower(),
            time_in_force="GTC",
            timestamp=1,
            qty=0,
            price=0,
            status=OrderStatus.NEW,
            deal_type=DealType.base_order,
        )

    api.place_futures_stop_limit_order.side_effect = place

    engine.open_deal()

    short = bot.position == Position.short
    assert [order["stop_price"] for order in submissions] == (
        [101, 95] if short else [99, 105]
    )
    # Both are reduce-only stop-limits: the stop loss, then the take profit.
    assert [order["stop"] for order in submissions] == (
        [StopDirection.up, StopDirection.down]
        if short
        else [StopDirection.down, StopDirection.up]
    )
    assert bot.orders[0].status == OrderStatus.CANCELED
    assert [order.deal_type for order in bot.orders[-2:]] == [
        DealType.stop_loss,
        DealType.take_profit,
    ]
    assert bot.status == Status.active


@pytest.mark.parametrize(
    "outcome",
    [
        "not_acknowledged",
        "cancel_rejected",
        "still_open",
        "filled",
        "unrelated_error",
        "history_unavailable",
        "unrecorded_partial_fill",
    ],
)
def test_ambiguous_cancellation_cannot_submit_another_stop(replacement, outcome):
    engine, api, live, snapshots, target = replacement
    if outcome == "not_acknowledged":
        # KuCoin acknowledged a different stop, not this one.
        api.cancel_protective_orders.side_effect = None
        api.cancel_protective_orders.return_value = ["another-stop"]
    elif outcome == "cancel_rejected":
        # KuCoin answered with a non-200 code for the stop: not acknowledged.
        api.cancel_protective_orders.side_effect = None
        api.cancel_protective_orders.return_value = []
    elif outcome == "still_open":
        api.cancel_protective_orders.side_effect = None
        api.cancel_protective_orders.return_value = ["old-stop"]
    elif outcome == "filled":
        api.get_order_execution.return_value = (18, target, 1000)
    elif outcome == "unrelated_error":
        # Not KuCoin's "order not found": get_order raises it unchanged.
        api.get_order.side_effect = RestError(
            msg="invalid parameters",
            response=SimpleNamespace(code="100001", message="Invalid parameter"),
        )
    elif outcome == "history_unavailable":
        api.get_order_execution.side_effect = TimeoutError("history unavailable")
    else:
        # The stop executed 6 contracts that order_updates has not recorded.
        api.get_order_execution.return_value = (6, target, 1000)

    with pytest.raises((RestError, BinbotErrors, TimeoutError)):
        engine.place_trailing_stop_loss()
    api.place_futures_stop_limit_order.assert_not_called()
    assert engine.active_bot.orders[0].status == OrderStatus.NEW
    assert snapshots[0]["deal"]["stop_loss_price"] == target
    if outcome == "unrelated_error":
        api.get_order_execution.assert_not_called()


def test_tighter_trailing_target_survives_failure_before_cancel_acknowledgement(
    replacement,
):
    engine, api, live, snapshots, target = replacement
    api.cancel_protective_orders.side_effect = TimeoutError(
        "lost cancellation response"
    )
    with pytest.raises(TimeoutError):
        engine.place_trailing_stop_loss()
    restarted = BotModel.model_validate(snapshots[-1])
    assert restarted.deal.stop_loss_price == target
    assert restarted.orders[0].status == OrderStatus.NEW
    api.place_futures_stop_limit_order.assert_not_called()
    assert len(live) == 1


def test_stop_list_outage_never_cancels_working_native_protection(replacement):
    engine, api, live, snapshots, target = replacement
    api.list_protective_orders.side_effect = TimeoutError("temporary outage")
    engine.place_trailing_stop_loss()
    api.cancel_protective_orders.assert_not_called()
    api.place_futures_stop_limit_order.assert_not_called()
    assert len(live) == 1


def test_triggered_stop_limit_waiting_at_its_limit_is_not_replaced(replacement):
    """KuCoin drops a triggered stop from the stop list; it still protects."""
    engine, api, live, snapshots, target = replacement
    live.clear()
    api.get_order.return_value = _exchange_order(
        "old-stop",
        symbol=SYMBOL,
        size=18,
        filled_size=6,
        triggered=True,
        is_active=True,
    )

    engine.place_trailing_stop_loss()
    engine.reconcile_trailing_stop_loss(position_qty=12)

    api.cancel_protective_orders.assert_not_called()
    api.cancel_order.assert_not_called()
    api.place_futures_stop_limit_order.assert_not_called()
    assert engine.active_bot.orders[0].status == OrderStatus.NEW


def test_recorded_partial_stop_fill_does_not_block_cancelling_the_rest(replacement):
    """A missed stop-limit must stay closable after a partial fill."""
    engine, api, live, snapshots, target = replacement
    live.clear()
    engine.active_bot.orders[0].qty = 6
    engine.active_bot.orders[0].price = target
    engine.active_bot.orders[0].status = OrderStatus.PARTIALLY_FILLED
    api.get_order.side_effect = [
        _exchange_order(
            "old-stop", symbol=SYMBOL, size=18, filled_size=6, is_active=True
        ),
        _exchange_order(
            "old-stop",
            status=OrderStatus.CANCELED,
            symbol=SYMBOL,
            size=18,
            filled_size=6,
            is_active=False,
            cancel_requested=True,
        ),
    ]
    api.cancel_order.return_value = True

    engine.cancel_current_sl()

    api.cancel_order.assert_called_once_with(SYMBOL, "old-stop")
    stop = engine.active_bot.orders[0]
    assert stop.status == OrderStatus.CANCELED
    assert (stop.qty, stop.price) == (6, target)
    assert engine.active_bot.deal.conditional_close_order is None


def test_fill_racing_the_cancel_beyond_recorded_quantity_still_blocks(replacement):
    engine, api, live, snapshots, target = replacement
    live.clear()
    engine.active_bot.orders[0].qty = 6
    engine.active_bot.orders[0].status = OrderStatus.PARTIALLY_FILLED
    api.get_order.side_effect = [
        _exchange_order(
            "old-stop", symbol=SYMBOL, size=18, filled_size=6, is_active=True
        ),
        _exchange_order(
            "old-stop",
            status=OrderStatus.CANCELED,
            symbol=SYMBOL,
            size=18,
            filled_size=8,
            is_active=False,
            cancel_requested=True,
        ),
    ]
    api.cancel_order.return_value = True

    with pytest.raises(BinbotErrors, match="filled during cancellation"):
        engine.cancel_current_sl()
