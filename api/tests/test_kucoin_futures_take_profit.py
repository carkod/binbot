from typing import Any
from unittest.mock import Mock

import pytest
from pybinbot import (
    DealType,
    ExchangeOrder,
    OrderBase,
    OrderModel,
    OrderSide,
    OrderStatus,
    Position,
    Status,
    StopDirection,
)
from pybinbot.models.deal import ConditionalCloseOrder

from tests.test_kucoin_futures_stop_loss import (
    _done_order,
    _exchange_order,
    _make_deal,
    _position,
    _stop_order,
)

TARGETS = {Position.long: 102.4, Position.short: 97.6}


class OrderLookups:
    """Fake `get_order`. KuCoin finds an order by its id or by its client ID;
    a test answers each lookup with `by_id` and `by_client_oid`. None is
    KuCoin's "order not found"."""

    def __init__(self, symbol: str) -> None:
        self.by_id = Mock(side_effect=lambda order_id: _done_order(symbol, order_id))
        self.by_client_oid = Mock(return_value=None)

    def __call__(
        self, symbol: str, order_id: str | None = None, client_oid: str | None = None
    ) -> ExchangeOrder | None:
        if order_id is not None:
            return self.by_id(order_id)
        return self.by_client_oid(client_oid)


def _take_profit_deal(position: Position = Position.long, **kwargs) -> Any:
    deal = _make_deal(position=position, **kwargs)
    bot = deal.active_bot
    bot.status = Status.active
    bot.take_profit = 2.4
    bot.trailing = False
    bot.deal.take_profit_price = TARGETS[position]
    deal.current_position_quantity = lambda: 10
    # KuCoin does not know the take profit's client ID yet.
    deal.kucoin_futures_api.get_order = OrderLookups(deal.kucoin_symbol)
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
        (Position.long, OrderSide.sell, StopDirection.up),
        (Position.short, OrderSide.buy, StopDirection.down),
    ],
)
def test_native_take_profit_is_a_reduce_only_conditional_limit_at_the_target(
    position, side, stop
) -> None:
    deal = _take_profit_deal(position)
    placed: list[dict[str, Any]] = []

    def place_stop_limit_order(**kwargs: Any) -> OrderBase:
        placed.append(kwargs)
        return _placed_response()

    # The stop-limit method is reduce-only on every exchange.
    deal.kucoin_futures_api.place_futures_stop_limit_order = place_stop_limit_order

    deal.place_take_profit(10)

    target = TARGETS[position]
    assert len(placed) == 1
    assert placed[0]["side"] == side
    assert placed[0]["stop"] == stop
    assert placed[0]["stop_price"] == target
    assert placed[0]["price"] == target
    assert placed[0]["size"] == 10
    row = deal.active_bot.orders[0]
    assert row.deal_type == DealType.take_profit
    assert row.requested_qty == 10
    assert row.stop_price == target


def test_native_take_profit_is_not_placed_while_trailing() -> None:
    """Trailing and a fixed take profit are alternative exits; the terminal keeps
    the fixed percentage when trailing is switched on."""
    deal = _take_profit_deal()
    deal.active_bot.trailing = True
    deal.kucoin_futures_api.place_futures_stop_limit_order = Mock()

    deal.reconcile_take_profit()

    deal.kucoin_futures_api.place_futures_stop_limit_order.assert_not_called()


def test_accepted_take_profit_stays_new_until_order_updates_confirms_execution() -> (
    None
):
    deal = _take_profit_deal()
    deal.kucoin_futures_api.place_futures_stop_limit_order = Mock(
        return_value=_placed_response(order_id="tp-ack")
    )
    deal.kucoin_futures_api.get_order = Mock(
        side_effect=AssertionError("Lookups belong to order_updates")
    )

    deal.place_take_profit(10)

    order = deal.active_bot.orders[0]
    assert order.order_id == "tp-ack"
    assert order.status == OrderStatus.NEW
    assert order.qty == 0
    assert order.requested_qty == 10
    assert order.stop_price == 102.4


def test_a_replacement_take_profit_never_reuses_a_cancelled_order_identity() -> None:
    deal = _take_profit_deal()
    oids: list[str] = []

    def place_stop_limit_order(**kwargs: Any) -> OrderBase:
        oids.append(kwargs["client_oid"])
        return _placed_response()

    deal.kucoin_futures_api.place_futures_stop_limit_order = place_stop_limit_order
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
    deal.kucoin_futures_api.list_protective_orders = lambda symbol: [
        _stop_order("tp-1", 102.4, take_profit=True, size=8)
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
    deal.kucoin_futures_api.list_protective_orders = lambda symbol: []
    deal.kucoin_futures_api.get_order = lambda symbol, order_id=None: _exchange_order(
        "tp-1", is_active=True, triggered=True, price=102.4, size=10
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
    deal.kucoin_futures_api.list_protective_orders = lambda symbol: []
    deal.kucoin_futures_api.get_order = lambda symbol, order_id=None: _exchange_order(
        "tp-1", is_active=True, triggered=True, price=102.4, size=10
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

    def place_stop_limit_order(**kwargs: Any) -> OrderBase:
        placed.append(kwargs)
        return _placed_response()

    # The stop-limit method is reduce-only on every exchange.
    deal.kucoin_futures_api.place_futures_stop_limit_order = place_stop_limit_order

    bot = deal.open_deal()

    assert bot.status == Status.active
    assert len(placed) == 1
    assert placed[0]["stop_price"] == 102.4


def test_activation_places_take_profit_after_order_updates_records_cancellation() -> (
    None
):
    deal = _take_profit_deal()
    row = _take_profit_row(status=OrderStatus.CANCELED)
    deal.active_bot.orders = [row]
    deal.kucoin_futures_api.get_order = Mock(
        side_effect=AssertionError("Lookups belong to order_updates")
    )
    deal.place_take_profit = Mock()

    deal.reconcile_take_profit()

    assert row.status == OrderStatus.CANCELED
    deal.place_take_profit.assert_called_once_with(10)


@pytest.mark.parametrize(
    "failed_reconciler", ["reconcile_exchange_sl", "reconcile_take_profit"]
)
def test_filled_entry_stays_active_when_native_protection_submission_fails(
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
    deal.kucoin_futures_api.list_protective_orders = lambda symbol: [
        _stop_order("tp-1", 102.4, take_profit=True, size=10),
        _stop_order("sl-1", 98, size=10),
    ]

    assert deal._exchange_stop_loss_details() == (True, 98.0, 10.0)

    deal.kucoin_futures_api.list_protective_orders = lambda symbol: [
        _stop_order("tp-1", 102.4, take_profit=True, size=10),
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
    deal.kucoin_futures_api.list_protective_orders = lambda symbol: [
        _stop_order("tp-1", 102.4, take_profit=True, size=10),
        _stop_order("sl-1", 98, size=10),
    ]

    def cancel_protective_orders(symbol: str, ids: list[str]) -> list[str]:
        cancelled.append(list(ids))
        return list(ids)

    deal.kucoin_futures_api.cancel_protective_orders = cancel_protective_orders
    deal.kucoin_futures_api.get_order = lambda symbol, order_id=None: _exchange_order(
        order_id,
        status=OrderStatus.CANCELED,
        is_active=False,
        cancel_requested=True,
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
    deal.kucoin_futures_api.get_position = lambda symbol: _position(6)
    deal._close_with_market_fallback = lambda side, qty, market_only=False: [
        (_placed_response(order_id="close-1", qty=6, price=99.0), 6.0, 99.0)
    ]

    bot = deal.close_all()

    assert bot.deal.closing_qty == 10
    assert bot.deal.closing_price == pytest.approx(101.4)
