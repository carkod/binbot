import types
from typing import Any, cast
from unittest.mock import Mock

import pytest
from kucoin_universal_sdk.generate.futures.order.model_add_order_req import (
    AddOrderReq,
)
from kucoin_universal_sdk.model.common import RestError
from pybinbot import DealType, OrderBase, OrderModel, OrderStatus, Position, Status
from pybinbot.models.deal import ConditionalCloseOrder

from tests.test_kucoin_futures_stop_loss import (
    _make_deal,
    _stop_order,
)

TARGETS = {Position.long: 102.4, Position.short: 97.6}


def _not_found() -> RestError:
    response = types.SimpleNamespace(code="100001", message="order not found")
    return RestError(msg="order not found", response=cast(Any, response))


def _take_profit_deal(position: Position = Position.long, **kwargs) -> Any:
    deal = _make_deal(position=position, **kwargs)
    bot = deal.active_bot
    bot.status = Status.active
    bot.take_profit = 2.4
    bot.trailing = False
    bot.deal.take_profit_price = TARGETS[position]
    deal.current_position_quantity = lambda: 10
    deal.kucoin_futures_api.retrieve_order_by_client_oid = Mock(
        side_effect=_not_found()
    )
    return deal


def _placed_response(**kwargs) -> OrderBase:
    fields: dict[str, Any] = dict(
        order_id="tp-1",
        pair="BEATUSDTM",
        order_type="limit",
        time_in_force="GTC",
        order_side="sell",
        price=0,
        qty=0,
        timestamp=1,
        status=OrderStatus.NEW,
        deal_type=DealType.take_profit,
    )
    fields.update(kwargs)
    return OrderBase(**fields)


def _take_profit_row(**kwargs) -> OrderModel:
    fields: dict[str, Any] = dict(
        order_id="tp-1",
        pair="BEATUSDTM",
        order_type="limit",
        time_in_force="GTC",
        order_side="sell",
        price=0,
        stop_price=102.4,
        requested_qty=10,
        qty=0,
        timestamp=1,
        status=OrderStatus.NEW,
        deal_type=DealType.take_profit,
    )
    fields.update(kwargs)
    return OrderModel(**fields)


@pytest.mark.parametrize(
    "position,side,stop",
    [
        (Position.long, AddOrderReq.SideEnum.SELL, AddOrderReq.StopEnum.UP),
        (Position.short, AddOrderReq.SideEnum.BUY, AddOrderReq.StopEnum.DOWN),
    ],
)
def test_native_take_profit_is_a_reduce_only_conditional_limit_at_the_target(
    position, side, stop
) -> None:
    deal = _take_profit_deal(position)
    placed: list[dict[str, Any]] = []

    def place_futures_order(**kwargs: Any) -> OrderBase:
        placed.append(kwargs)
        return _placed_response()

    deal.kucoin_futures_api.place_futures_order = place_futures_order

    deal.place_take_profit(10)

    target = TARGETS[position]
    assert len(placed) == 1
    assert placed[0]["side"] == side
    assert placed[0]["stop"] == stop
    assert placed[0]["stop_price"] == target
    assert placed[0]["price"] == target
    assert placed[0]["size"] == 10
    assert placed[0]["reduce_only"] is True
    row = deal.active_bot.orders[0]
    assert row.deal_type == DealType.take_profit
    assert row.requested_qty == 10
    assert row.stop_price == target


def test_native_take_profit_is_not_placed_while_trailing() -> None:
    """Trailing and a fixed take profit are alternative exits; the terminal keeps
    the fixed percentage when trailing is switched on."""
    deal = _take_profit_deal()
    deal.active_bot.trailing = True
    deal.kucoin_futures_api.place_futures_order = Mock()

    deal.reconcile_take_profit()

    deal.kucoin_futures_api.place_futures_order.assert_not_called()


def test_a_lost_acknowledgement_adopts_the_order_instead_of_duplicating_it() -> None:
    deal = _take_profit_deal()
    deal.kucoin_futures_api.retrieve_order_by_client_oid = Mock(
        return_value=types.SimpleNamespace(
            id="tp-lost",
            avg_deal_price=0,
            filled_size=0,
            created_at=5,
            status=types.SimpleNamespace(value="open"),
        )
    )
    deal.kucoin_futures_api.place_futures_order = Mock()

    deal.place_take_profit(10)

    deal.kucoin_futures_api.place_futures_order.assert_not_called()
    assert [row.order_id for row in deal.active_bot.orders] == ["tp-lost"]


def test_a_replacement_take_profit_never_reuses_a_cancelled_order_identity() -> None:
    deal = _take_profit_deal()
    oids: list[str] = []

    def place_futures_order(**kwargs: Any) -> OrderBase:
        oids.append(kwargs["client_oid"])
        return _placed_response()

    deal.kucoin_futures_api.place_futures_order = place_futures_order
    deal.place_take_profit(10)
    deal.active_bot.orders[0].status = OrderStatus.CANCELED
    deal.place_take_profit(10)

    assert len(set(oids)) == 2


def test_reconcile_cancels_the_take_profit_once_trailing_is_on() -> None:
    deal = _take_profit_deal()
    deal.active_bot.orders = [_take_profit_row()]
    deal.active_bot.trailing = True
    cancelled: list[Any] = []
    deal.cancel_current_sl = lambda **kwargs: cancelled.append(kwargs)

    deal.reconcile_take_profit()

    assert cancelled == [{"deal_type": DealType.take_profit}]


def test_reconcile_replaces_a_take_profit_whose_size_drifted() -> None:
    deal = _take_profit_deal()
    deal.active_bot.orders = [_take_profit_row(requested_qty=8)]
    deal.kucoin_futures_api.get_all_stop_loss_orders = lambda symbol: [
        _stop_order(id="tp-1", stop_price="102.4", size=8, stop="up")
    ]
    cancelled: list[Any] = []
    placed: list[Any] = []
    deal.cancel_current_sl = lambda **kwargs: cancelled.append(kwargs)
    deal.place_take_profit = lambda qty: placed.append(qty)

    deal.reconcile_take_profit()

    assert cancelled == [{"deal_type": DealType.take_profit}]
    assert placed == [10]


def test_reconcile_keeps_a_triggered_take_profit_that_is_resting_as_a_limit() -> None:
    """A triggered stop leaves the stop list while its limit order rests."""
    deal = _take_profit_deal()
    deal.active_bot.orders = [_take_profit_row()]
    deal.kucoin_futures_api.get_all_stop_loss_orders = lambda symbol: []
    deal.kucoin_futures_api.retrieve_order = lambda order_id: types.SimpleNamespace(
        is_active=True, filled_size=0, price="102.4", size=10
    )
    deal.place_take_profit = Mock()
    deal.cancel_current_sl = Mock()

    deal.reconcile_take_profit()

    deal.place_take_profit.assert_not_called()
    deal.cancel_current_sl.assert_not_called()


def test_a_triggered_take_profit_is_replaced_when_the_target_changed() -> None:
    """Update Deal raised the target after the old limit triggered and rested."""
    deal = _take_profit_deal()
    deal.active_bot.deal.take_profit_price = 105.0
    deal.active_bot.orders = [_take_profit_row()]
    deal.kucoin_futures_api.get_all_stop_loss_orders = lambda symbol: []
    deal.kucoin_futures_api.retrieve_order = lambda order_id: types.SimpleNamespace(
        is_active=True, filled_size=0, price="102.4", size=10
    )
    cancelled: list[Any] = []
    deal.cancel_current_sl = lambda **kwargs: cancelled.append(kwargs)
    deal.place_take_profit = Mock()

    deal.reconcile_take_profit()

    assert cancelled == [{"deal_type": DealType.take_profit}]
    deal.place_take_profit.assert_called_once_with(10)


def test_a_filled_entry_gets_its_take_profit_while_the_bot_is_still_pending() -> None:
    """open_deal reconciles a just-filled entry before promoting it to active."""
    deal = _take_profit_deal()
    deal.active_bot.status = Status.pending
    deal.active_bot.orders = [
        _take_profit_row(
            order_id="entry",
            deal_type=DealType.base_order,
            order_side="buy",
            price=100.0,
            qty=10,
            status=OrderStatus.FILLED,
        )
    ]
    deal.reconcile_exchange_sl = lambda: None
    placed: list[dict[str, Any]] = []

    def place_futures_order(**kwargs: Any) -> OrderBase:
        placed.append(kwargs)
        return _placed_response()

    deal.kucoin_futures_api.place_futures_order = place_futures_order

    bot = deal.open_deal()

    assert bot.status == Status.active
    assert len(placed) == 1
    assert placed[0]["stop_price"] == 102.4
    assert placed[0]["reduce_only"] is True


def test_reconcile_places_a_take_profit_the_exchange_cancelled() -> None:
    deal = _take_profit_deal()
    row = _take_profit_row()
    deal.active_bot.orders = [row]
    deal.kucoin_futures_api.get_all_stop_loss_orders = lambda symbol: []
    deal.kucoin_futures_api.retrieve_order = lambda order_id: types.SimpleNamespace(
        is_active=False, filled_size=0
    )
    deal.place_take_profit = Mock()

    deal.reconcile_take_profit()

    assert row.status == OrderStatus.CANCELED
    deal.place_take_profit.assert_called_once_with(10)


@pytest.mark.parametrize(
    "failed_reconciler", ["reconcile_exchange_sl", "reconcile_take_profit"]
)
def test_filled_entry_remains_active_for_streaming_retries_when_protection_fails(
    failed_reconciler,
) -> None:
    deal = _take_profit_deal()
    deal.active_bot.status = Status.pending
    deal.active_bot.orders = [
        _take_profit_row(
            order_id="entry",
            deal_type=DealType.base_order,
            qty=10,
            price=100,
            status=OrderStatus.FILLED,
        )
    ]
    deal.controller = Mock()
    deal.reconcile_exchange_sl = Mock()
    deal.reconcile_take_profit = Mock()
    getattr(deal, failed_reconciler).side_effect = TimeoutError("exchange unavailable")

    with pytest.raises(TimeoutError, match="exchange unavailable"):
        deal.open_deal()

    assert deal.active_bot.status == Status.active
    assert deal.active_bot.deal.opening_price == 100
    deal.controller.save.assert_called_once_with(deal.active_bot)


def test_stop_loss_reconciliation_ignores_the_take_profit_stop_order() -> None:
    deal = _take_profit_deal()
    deal.kucoin_futures_api.get_all_stop_loss_orders = lambda symbol: [
        _stop_order(id="tp-1", stop_price="102.4", size=10, stop="up"),
        _stop_order(id="sl-1", stop_price="98", size=10, stop="down"),
    ]

    assert deal._exchange_stop_loss_details() == (True, 98.0, 10.0)

    deal.kucoin_futures_api.get_all_stop_loss_orders = lambda symbol: [
        _stop_order(id="tp-1", stop_price="102.4", size=10, stop="up"),
    ]

    assert deal._exchange_stop_loss_details() == (True, None, None)


def test_cancelling_the_take_profit_leaves_the_stop_loss_identity_alone() -> None:
    deal = _take_profit_deal()
    intent = ConditionalCloseOrder(
        client_oid="sl",
        order_id="sl-1",
        requested_qty=10,
        stop_price=98.0,
        deal_type=DealType.stop_loss,
    )
    deal.active_bot.deal.conditional_close_order = intent
    stop_loss_row = _take_profit_row(
        order_id="sl-1", deal_type=DealType.stop_loss, stop_price=98.0
    )
    deal.active_bot.orders = [stop_loss_row, _take_profit_row()]
    cancelled: list[list[str]] = []
    deal.kucoin_futures_api.get_all_stop_loss_orders = lambda symbol: [
        _stop_order(id="tp-1", stop_price="102.4", size=10, stop="up"),
        _stop_order(id="sl-1", stop_price="98", size=10, stop="down"),
    ]

    def batch_cancel_stop_loss_orders(ids: list[str]) -> None:
        cancelled.append(list(ids))

    deal.kucoin_futures_api.batch_cancel_stop_loss_orders = (
        batch_cancel_stop_loss_orders
    )
    deal.kucoin_futures_api.retrieve_order = lambda order_id: types.SimpleNamespace(
        id=order_id, is_active=False, filled_size=0
    )

    deal.cancel_current_sl(deal_type=DealType.take_profit)

    assert cancelled == [["tp-1"]]
    assert deal.active_bot.deal.conditional_close_order is intent
    assert stop_loss_row.status == OrderStatus.NEW
    assert deal.active_bot.orders[1].status == OrderStatus.CANCELED


def test_a_partial_take_profit_fill_is_blended_into_a_panic_close() -> None:
    """Four of ten contracts fill at 105 through the take profit, then a panic
    close sells the other six at 99: the deal closes ten at 101.40."""
    deal = _take_profit_deal()
    deal.active_bot.orders = [
        _take_profit_row(qty=4, price=105.0, status=OrderStatus.PARTIALLY_FILLED)
    ]

    def cancel_current_sl(*, deal_type: DealType | None = None) -> None:
        for row in deal.active_bot.orders:
            if deal_type == DealType.take_profit and row.deal_type == deal_type:
                row.status = OrderStatus.CANCELED

    deal.cancel_current_sl = cancel_current_sl
    deal.kucoin_futures_api.get_futures_position = lambda symbol: types.SimpleNamespace(
        current_qty=6
    )
    deal._close_with_market_fallback = lambda side, qty, market_only=False: [
        (_placed_response(order_id="close-1", qty=6, price=99.0), 6.0, 99.0)
    ]

    bot = deal.close_all()

    assert bot.deal.closing_qty == 10
    assert bot.deal.closing_price == pytest.approx(101.4)
