from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock, call

import pytest
from kucoin_universal_sdk.generate.futures.order import (
    GetOrderListResp,
    GetOrderListItems,
)
from kucoin_universal_sdk.model.common import RestError
from pybinbot import (
    BotBase,
    BotModel,
    DealType,
    ExchangeId,
    MarketType,
    OrderStatus,
    RecoveryParams,
    Status,
)

from api.databases.crud.bot_crud import BotTableCrud
from streaming.futures_position import FuturesPosition
from streaming.lifecycle import Lifecycle
from tests.test_kucoin_futures_stop_loss import (
    _exchange_order,
    _position,
    _stop_order,
)
from tests.test_kucoin_futures_take_profit import (
    _placed_response,
    _take_profit_deal,
    _take_profit_row,
)


@pytest.fixture
def native_order():
    deal = _take_profit_deal()
    bot = deal.active_bot
    bot.market_type = MarketType.FUTURES
    bot.stop_loss = 0
    bot.deal.current_position_qty = 10
    bot.deal.opening_qty = 10
    bot.orders = [
        _take_profit_row(
            order_id="entry",
            deal_type=DealType.base_order,
            qty=10,
            price=100,
            status=OrderStatus.FILLED,
        )
    ]
    crud = BotTableCrud()
    bot.id = crud.create(BotBase.model_validate(bot.model_dump())).id
    bot.orders[0].order_id = f"entry-{bot.id}"
    crud.save(bot)
    deal.controller = BotTableCrud(runtime_only=True)
    deal.matching_exchange_fill_timestamp = Mock(return_value=2000)
    api = deal.kucoin_futures_api
    api.place_futures_stop_limit_order = Mock(return_value=_placed_response())
    api.get_position = Mock(return_value=_position(6))
    api.futures_order_api = SimpleNamespace(
        get_order_list=Mock(return_value=GetOrderListResp(items=[], total_page=1))
    )
    position = cast(Any, FuturesPosition.__new__(FuturesPosition))
    position.execution = deal
    position.base_streaming = SimpleNamespace(
        exchange=ExchangeId.KUCOIN,
        kucoin_futures_api=api,
        interval=SimpleNamespace(get_ms=lambda: 900_000),
    )
    position.price_precision = 2
    position.qty_precision = 0
    yield position, deal, crud
    crud.delete([str(bot.id)])


def test_order_updates_recovers_lost_ack_and_includes_partial_fill_in_panic_close(
    native_order,
):
    position, deal, crud = native_order
    api = deal.kucoin_futures_api

    def submit(**kwargs):
        # The existing row is saved before the HTTP request can lose its response.
        saved = crud.get_one(bot_id=str(deal.active_bot.id))
        pending = saved.orders[-1]
        assert pending.order_id == f"pending:{kwargs['client_oid']}"
        assert pending.status == OrderStatus.NEW
        assert pending.requested_qty == 10
        raise TimeoutError("response lost")

    api.place_futures_stop_limit_order.side_effect = submit
    deal.place_take_profit(10)
    before_ack = BotModel.dump_from_table(crud.get_one(bot_id=str(deal.active_bot.id)))
    original_client_id = before_ack.orders[-1].client_oid
    # Restart with the saved row while four contracts have filled on KuCoin.
    deal.active_bot = before_ack.model_copy(deep=True)
    deal.active_bot.deal.current_position_qty = 6
    api.get_order.by_client_oid.return_value = _exchange_order(
        "tp-accepted",
        client_oid=original_client_id,
        filled_size=4,
        avg_price=105,
        price=105,
        size=10,
        is_active=True,
    )
    position.order_updates()

    api.get_order.by_client_oid.assert_called_with(original_client_id)
    api.place_futures_stop_limit_order.assert_called_once()

    saved = BotModel.dump_from_table(crud.get_one(bot_id=str(deal.active_bot.id)))
    take_profits = [
        order for order in saved.orders if order.deal_type == DealType.take_profit
    ]
    assert len(take_profits) == 1
    assert take_profits[0].order_id == "tp-accepted"
    assert take_profits[0].qty == 4
    assert take_profits[0].requested_qty == 10
    assert take_profits[0].status == OrderStatus.NEW

    # An older snapshot cannot restore the pending ID or erase the four fills.
    deal.controller.save(before_ack)
    saved = BotModel.dump_from_table(crud.get_one(bot_id=str(deal.active_bot.id)))
    assert saved.orders[-1].order_id == "tp-accepted"
    assert saved.orders[-1].qty == 4
    deal.active_bot = saved
    deal._close_with_market_fallback = lambda *args, **kwargs: [
        (_placed_response(order_id="panic", qty=6, price=99), 6, 99)
    ]
    closed = deal.close_all()
    assert closed.deal.closing_qty == 10
    assert closed.deal.closing_price == pytest.approx(101.4)


def test_rejected_take_profit_is_logged_and_does_not_block_panic_close(native_order):
    position, deal, crud = native_order
    api = deal.kucoin_futures_api
    api.place_futures_stop_limit_order.side_effect = RestError(
        response=SimpleNamespace(code="300003", message="Balance not enough"), msg=""
    )
    deal.place_take_profit(10)
    rejected = deal.active_bot.orders[-1]
    assert rejected.status == OrderStatus.REJECTED
    assert any("submission rejected" in log for log in deal.active_bot.logs)
    api.get_position.return_value = _position(10)
    deal._close_with_market_fallback = lambda *args, **kwargs: [
        (
            _placed_response(order_id=f"close-{deal.active_bot.id}", qty=10, price=99),
            10,
            99,
        )
    ]
    closed = deal.close_all(market_only=True)
    assert closed.status == Status.completed
    assert closed.deal.closing_qty == 10
    assert crud.get_active_for_symbol(closed.pair) is None


@pytest.mark.parametrize("filled_type", [DealType.take_profit, DealType.stop_loss])
def test_native_close_stays_active_until_remaining_protection_cancellation_is_confirmed(
    native_order, filled_type
):
    position, deal, crud = native_order
    bot = deal.active_bot
    remaining_type = (
        DealType.stop_loss
        if filled_type == DealType.take_profit
        else DealType.take_profit
    )
    filled_id, remaining_id = f"filled-{bot.id}", f"remaining-{bot.id}"
    bot.orders.extend(
        [
            _take_profit_row(order_id=filled_id, deal_type=filled_type),
            _take_profit_row(order_id=remaining_id, deal_type=remaining_type),
        ]
    )
    live = [True]
    cancel_attempts = []
    api = deal.kucoin_futures_api

    def details(order_id):
        if order_id == filled_id:
            return _exchange_order(
                order_id,
                status=OrderStatus.FILLED,
                filled_size=10,
                avg_price=105,
                price=105,
                is_active=False,
            )
        if live[0]:
            return _exchange_order(order_id, price=105, size=10, is_active=True)
        return _exchange_order(
            order_id,
            status=OrderStatus.CANCELED,
            price=105,
            size=10,
            is_active=False,
            cancel_requested=True,
        )

    def cancel(symbol, order_id):
        # Completion must never be persisted ahead of the exchange cancellation.
        assert crud.get_one(bot_id=str(bot.id)).status == Status.active
        cancel_attempts.append(order_id)
        if len(cancel_attempts) == 1:
            raise TimeoutError("Cancellation response lost")
        live[0] = False
        return True

    api.get_order.by_id = Mock(side_effect=details)
    api.cancel_order = Mock(side_effect=cancel)
    api.get_position.return_value = None
    crud.save(bot)
    position.order_updates()

    saved = BotModel.dump_from_table(crud.get_one(bot_id=str(bot.id)))
    assert saved.status == Status.active
    assert saved.deal.closing_qty == 10
    assert saved.deal.current_position_qty == 0
    assert crud.get_active_for_symbol(bot.pair).id == bot.id

    # Restart from the saved state; retry cleanup without submitting another exit.
    deal.active_bot = saved
    position.order_updates()
    saved = BotModel.dump_from_table(crud.get_one(bot_id=str(bot.id)))
    assert cancel_attempts == [remaining_id, remaining_id]
    assert saved.status == Status.completed
    assert saved.orders[-1].status == OrderStatus.CANCELED
    assert saved.deal.closing_price == 105
    # No other exit: the fake has no limit or market order methods either.
    api.place_futures_stop_limit_order.assert_not_called()


def test_recovery_handoff_waits_for_the_source_take_profit_to_be_resolved(native_order):
    position, deal, crud = native_order
    bot = deal.active_bot
    bot.recovery_params = RecoveryParams()
    stop_id = f"stop-{bot.id}"
    bot.orders.append(
        _take_profit_row(order_id=stop_id, deal_type=DealType.stop_loss, stop_price=98)
    )
    api = deal.kucoin_futures_api
    api.place_futures_stop_limit_order.side_effect = TimeoutError(
        "Submission response lost"
    )
    deal.place_take_profit(10)
    api.get_order.by_id = Mock(
        return_value=_exchange_order(
            stop_id,
            status=OrderStatus.FILLED,
            filled_size=10,
            avg_price=98,
            price=98,
            is_active=False,
        )
    )
    api.get_position.return_value = None
    position.order_updates()

    handoff = Mock()
    deal.controller.complete_with_recovery = handoff
    lifecycle = Lifecycle(execution=deal, base_streaming=position.base_streaming)
    lifecycle.exit(98)

    assert bot.status == Status.active
    assert bot.deal.closing_price == 98
    assert bot.orders[-1].status == OrderStatus.NEW
    assert crud.get_active_for_symbol(bot.pair).id == bot.id
    handoff.assert_not_called()


def test_activation_after_rejection_uses_a_new_identity_and_keeps_rejection_history(
    native_order,
):
    position, deal, crud = native_order
    api = deal.kucoin_futures_api
    api.place_futures_stop_limit_order.side_effect = RestError(
        response=SimpleNamespace(code="300003", message="Balance not enough"), msg=""
    )
    deal.place_take_profit(10)
    rejected = deal.active_bot.orders[-1]
    api.place_futures_stop_limit_order.side_effect = None
    api.place_futures_stop_limit_order.return_value = _placed_response(
        order_id=f"replacement-{deal.active_bot.id}"
    )
    deal.reconcile_take_profit()
    assert rejected.status == OrderStatus.REJECTED
    assert deal.active_bot.orders[-1].status == OrderStatus.NEW
    assert rejected.client_oid != deal.active_bot.orders[-1].client_oid


def test_pending_entry_is_selected_after_the_previous_trade_completed(
    native_order,
):
    position, deal, crud = native_order
    bot = deal.active_bot
    api = deal.kucoin_futures_api
    api.place_futures_stop_limit_order.side_effect = TimeoutError("response lost")
    deal.place_take_profit(10)
    bot.status = Status.completed
    bot.deal.closing_qty = 10
    bot.deal.closing_price = 99
    bot.deal.current_position_qty = 0
    bot.orders.append(
        _take_profit_row(
            order_id=f"panic-{bot.id}",
            deal_type=DealType.panic_close,
            qty=10,
            price=99,
            status=OrderStatus.FILLED,
        )
    )
    crud.save(bot)
    new_bot = crud.create(
        BotBase(pair=bot.pair, market_type=MarketType.FUTURES, status=Status.pending)
    )
    try:
        assert bot.pair in crud.get_active_pairs()
        assert crud.get_active_for_symbol(bot.pair).id == new_bot.id
    finally:
        crud.delete([str(new_bot.id)])


@pytest.mark.parametrize("take_profit,trailing", [(10, False), (0, False), (5, True)])
def test_pending_take_profit_edits_are_logged_after_stop_updates_and_reported_as_deferred(
    native_order, client, monkeypatch, take_profit, trailing
):
    position, deal, crud = native_order
    bot = deal.active_bot
    bot.take_profit = 5
    deal.recompute_derived_prices()
    api = deal.kucoin_futures_api
    api.place_futures_stop_limit_order.side_effect = TimeoutError("response lost")
    deal.place_take_profit(10)
    original = bot.orders[-1].model_copy(deep=True)
    bot.take_profit = take_profit
    bot.trailing = trailing
    crud.save(bot)
    events = []

    def update_stop():
        assert not any("update deferred" in log for log in bot.logs)
        events.append("stop_loss")

    deal.reconcile_exchange_sl = Mock(side_effect=update_stop)
    monkeypatch.setattr(
        "api.bots.routes.DealGateway",
        lambda *args, **kwargs: SimpleNamespace(open_deal=deal.open_deal),
    )
    response = client.post(f"/bot/activate/{bot.id}").json()
    assert events == ["stop_loss"]
    assert response["error"] == 1
    assert "take-profit change is deferred" in response["message"]
    assert bot.orders[-1].stop_price == original.stop_price
    assert bot.orders[-1].client_oid == original.client_oid
    assert any("update deferred" in log for log in bot.logs)
    saved = crud.get_one(bot_id=str(bot.id))
    assert any("update deferred" in log for log in saved.logs)
    api.place_futures_stop_limit_order.assert_called_once()


def test_pending_take_profit_is_logged_after_stop_cancellation_and_does_not_block_exit(
    native_order,
):
    position, deal, crud = native_order
    bot = deal.active_bot
    stop = _take_profit_row(
        order_id=f"stop-{bot.id}", deal_type=DealType.stop_loss, stop_price=98
    )
    bot.orders.append(stop)
    api = deal.kucoin_futures_api
    api.place_futures_stop_limit_order.side_effect = TimeoutError("response lost")
    deal.place_take_profit(10)
    pending = bot.orders[-1]
    events = []

    def cancel(*, deal_type=None):
        events.append("stop")
        stop.status = OrderStatus.CANCELED

    def close(*args, **kwargs):
        events.append("market")
        assert any("continuing the emergency exit" in log for log in bot.logs)
        return [
            (_placed_response(order_id=f"close-{bot.id}", qty=10, price=99), 10, 99)
        ]

    deal.cancel_current_sl = cancel
    deal._close_with_market_fallback = close
    api.get_position.return_value = _position(10)
    closed = deal.close_all(deal_type=DealType.stop_loss, market_only=True)
    assert events[:2] == ["stop", "market"]
    assert closed.status == Status.active
    assert closed.deal.closing_qty == 10
    assert pending.status == OrderStatus.NEW
    assert crud.get_active_for_symbol(bot.pair).id == bot.id


def test_panic_close_proceeds_before_ack_and_later_reconciles_the_earlier_partial_fill(
    native_order,
):
    position, deal, crud = native_order
    bot = deal.active_bot
    api = deal.kucoin_futures_api
    api.place_futures_stop_limit_order.side_effect = TimeoutError("response lost")
    deal.place_take_profit(10)
    api.get_position.return_value = _position(6)
    deal._close_with_market_fallback = lambda *args, **kwargs: [
        (
            _placed_response(
                order_id=f"panic-{bot.id}", qty=6, price=99, status=OrderStatus.FILLED
            ),
            6,
            99,
        )
    ]
    deal.close_all(market_only=True)
    assert bot.deal.closing_qty == 6
    assert crud.get_active_for_symbol(bot.pair).id == bot.id
    # KuCoin "done" after 4 of 10 contracts: the remainder was cancelled.
    api.get_order.by_client_oid.return_value = _exchange_order(
        f"tp-{bot.id}",
        status=OrderStatus.CANCELED,
        filled_size=4,
        avg_price=105,
        price=105,
        size=10,
        is_active=False,
        cancel_requested=True,
    )
    api.get_position.return_value = None
    position.order_updates()
    assert bot.deal.closing_qty == 10
    assert bot.deal.closing_price == pytest.approx(101.4)
    assert crud.get_active_for_symbol(bot.pair) is None


@pytest.mark.parametrize("delayed", [False, True])
def test_stop_fill_cleans_up_a_lost_ack_take_profit_even_when_lookup_is_delayed(
    native_order, delayed
):
    position, deal, crud = native_order
    bot = deal.active_bot
    stop_id, tp_id = f"stop-{bot.id}", f"tp-{bot.id}"
    bot.orders.append(
        _take_profit_row(order_id=stop_id, deal_type=DealType.stop_loss, stop_price=98)
    )
    api = deal.kucoin_futures_api
    api.place_futures_stop_limit_order.side_effect = TimeoutError("response lost")
    deal.place_take_profit(10)
    client_id = bot.orders[-1].client_oid
    live = [True]

    def details(order_id):
        if order_id == stop_id:
            return _exchange_order(
                stop_id,
                status=OrderStatus.FILLED,
                filled_size=10,
                avg_price=98,
                price=98,
                is_active=False,
            )
        assert order_id == tp_id
        if live[0]:
            return _exchange_order(
                tp_id,
                client_oid=client_id,
                price=105,
                size=10,
                created_at=2,
                is_active=True,
            )
        return _exchange_order(
            tp_id,
            status=OrderStatus.CANCELED,
            client_oid=client_id,
            price=105,
            size=10,
            created_at=2,
            is_active=False,
            cancel_requested=True,
        )

    def cancel(symbol, order_id):
        assert order_id == tp_id
        live[0] = False
        return True

    accepted = details(tp_id)
    api.get_order.by_id = Mock(side_effect=details)
    api.cancel_order = Mock(side_effect=cancel)
    api.get_position.return_value = None
    api.get_order.by_client_oid.return_value = None if delayed else accepted
    position.order_updates()
    assert bot.status == (Status.active if delayed else Status.completed)
    assert bot.deal.closing_qty == 10

    if delayed:
        assert live[0]
        assert crud.get_active_for_symbol(bot.pair).id == bot.id
        # A fresh streaming pass must still pick up this unsettled close.
        deal.active_bot = BotModel.dump_from_table(crud.get_active_for_symbol(bot.pair))
        api.get_order.by_client_oid.return_value = accepted
        position.order_updates()

    assert not live[0]
    assert deal.active_bot.status == Status.completed
    api.cancel_order.assert_called_once_with(deal.kucoin_symbol, tp_id)
    assert api.get_order.by_client_oid.call_args.args[0] == client_id
    assert crud.get_active_for_symbol(bot.pair) is None


def test_absent_take_profit_submission_expires_without_losing_its_client_identity(
    native_order, monkeypatch
):
    position, deal, crud = native_order
    api = deal.kucoin_futures_api
    api.place_futures_stop_limit_order.side_effect = TimeoutError("response lost")
    deal.place_take_profit(10)
    bot = deal.active_bot
    pending = bot.orders[-1]
    original_id = pending.client_oid
    bot.status = Status.active
    bot.deal.closing_qty = 10
    bot.deal.closing_price = 99
    bot.deal.current_position_qty = 0
    bot.orders.insert(
        1,
        _take_profit_row(
            order_id=f"panic-{bot.id}",
            deal_type=DealType.panic_close,
            qty=10,
            price=99,
            status=OrderStatus.FILLED,
        ),
    )
    crud.save(bot)
    monkeypatch.setattr(
        "streaming.futures_position.datetime",
        SimpleNamespace(
            now=lambda: SimpleNamespace(
                timestamp=lambda: (pending.timestamp + 300_001) / 1000
            )
        ),
    )
    api.get_order.by_client_oid.return_value = None
    position.order_updates()
    saved = crud.get_one(bot_id=str(bot.id))
    assert saved.orders[-1].status == OrderStatus.EXPIRED
    assert saved.orders[-1].client_oid == original_id
    assert crud.get_active_for_symbol(bot.pair) is None


def test_missing_client_lookup_adopts_a_triggered_partial_fill_from_paginated_order_history(
    native_order, monkeypatch
):
    position, deal, crud = native_order
    api = deal.kucoin_futures_api
    api.place_futures_stop_limit_order.side_effect = TimeoutError("response lost")
    deal.place_take_profit(10)
    pending = deal.active_bot.orders[-1]
    original_id = pending.client_oid
    monkeypatch.setattr(
        "streaming.futures_position.datetime",
        SimpleNamespace(
            now=lambda: SimpleNamespace(
                timestamp=lambda: (pending.timestamp + 300_001) / 1000
            )
        ),
    )
    api.get_order.by_client_oid.return_value = None
    history_id = f"tp-history-{deal.active_bot.id}"
    # A triggered take profit with 4 of 10 contracts filled, found by its id.
    api.get_order.by_id = Mock(
        return_value=_exchange_order(
            history_id,
            client_oid=original_id,
            filled_size=4,
            avg_price=105,
            price=105,
            size=10,
            is_active=True,
            is_conditional=True,
            triggered=True,
            trigger_price=105,
        )
    )
    api.futures_order_api.get_order_list.side_effect = [
        GetOrderListResp(
            items=[GetOrderListItems(id="unrelated", client_oid="other")], total_page=2
        ),
        GetOrderListResp(
            items=[
                GetOrderListItems(
                    id=history_id,
                    client_oid=original_id,
                    status="open",
                    filled_size=4,
                    avg_deal_price="105",
                    price="105",
                    size=10,
                    created_at=1,
                    stop="up",
                    stop_price_type="TP",
                )
            ],
            total_page=2,
        ),
    ]
    position.order_updates()
    api.get_order.by_id.assert_called_once_with(history_id)
    assert pending.order_id == history_id
    assert pending.qty == 4
    assert pending.price == 105
    assert pending.status == OrderStatus.NEW
    assert pending.client_oid == original_id
    assert api.futures_order_api.get_order_list.call_count == 2
    assert deal.active_bot.deal.current_position_qty == 6


def test_missing_client_lookup_adopts_native_stop_with_populated_trigger_enums(
    native_order, monkeypatch
):
    position, deal, crud = native_order
    api = deal.kucoin_futures_api
    api.place_futures_stop_limit_order.side_effect = TimeoutError("response lost")
    deal.place_take_profit(10)
    pending = deal.active_bot.orders[-1]
    original_id = pending.client_oid
    exchange_id = f"tp-native-{deal.active_bot.id}"
    monkeypatch.setattr(
        "streaming.futures_position.datetime",
        SimpleNamespace(
            now=lambda: SimpleNamespace(
                timestamp=lambda: (pending.timestamp + 300_001) / 1000
            )
        ),
    )
    api.get_order.by_client_oid.return_value = None
    api.list_protective_orders = Mock(
        return_value=[
            _stop_order(
                exchange_id,
                105,
                take_profit=True,
                client_oid=original_id,
                size=10,
                limit_price=105,
                created_at=1,
            )
        ]
    )
    position.order_updates()

    saved = crud.get_one(bot_id=str(deal.active_bot.id)).orders[-1]
    assert saved.order_id == exchange_id
    assert saved.client_oid == original_id
    assert saved.requested_qty == 10
    assert saved.qty == 0
    assert saved.status == OrderStatus.NEW
    api.place_futures_stop_limit_order.assert_called_once()
    api.futures_order_api.get_order_list.assert_not_called()


@pytest.mark.parametrize("source", ["native-stop", "order-history"])
def test_malformed_take_profit_match_keeps_pending_identity_and_reconciles_stop_fill(
    native_order, monkeypatch, source
):
    position, deal, crud = native_order
    bot = deal.active_bot
    api = deal.kucoin_futures_api
    stop_id = f"stop-{bot.id}"
    bot.orders.append(
        _take_profit_row(order_id=stop_id, deal_type=DealType.stop_loss, stop_price=98)
    )
    api.place_futures_stop_limit_order.side_effect = TimeoutError("response lost")
    deal.place_take_profit(10)
    pending = bot.orders[-1]
    original_id = pending.client_oid
    monkeypatch.setattr(
        "streaming.futures_position.datetime",
        SimpleNamespace(
            now=lambda: SimpleNamespace(
                timestamp=lambda: (pending.timestamp + 300_001) / 1000
            )
        ),
    )
    api.get_order.by_client_oid.return_value = None
    malformed_id = f"tp-malformed-{bot.id}"
    # KuCoin sends the matching order with a status the client cannot read.
    # A malformed match must not prevent other fills being read.
    if source == "native-stop":
        api.list_protective_orders = Mock(
            side_effect=ValueError("KuCoin sent an unreadable stop order")
        )
    else:
        api.futures_order_api.get_order_list.return_value = GetOrderListResp(
            items=[
                GetOrderListItems(
                    id=malformed_id,
                    client_oid=original_id,
                    status="invalid-status",
                    stop="up",
                    stop_price_type="TP",
                )
            ],
            total_page=1,
        )
    filled_stop = _exchange_order(
        stop_id,
        status=OrderStatus.FILLED,
        filled_size=10,
        avg_price=98,
        price=98,
        is_active=False,
    )

    def details(order_id):
        if order_id == malformed_id:
            raise ValueError(f"Order {order_id} has an unknown status")
        return filled_stop

    api.get_order.by_id = Mock(side_effect=details)
    api.get_position.return_value = None
    position.order_updates()

    assert api.get_order.by_id.call_args_list.count(call(stop_id)) == 1
    assert pending.order_id == f"pending:{original_id}"
    assert pending.client_oid == original_id
    assert pending.status == OrderStatus.NEW
    assert bot.status == Status.active
    assert bot.deal.closing_qty == 10
    assert bot.deal.closing_price == 98
    assert any("acknowledgement still unresolved" in log for log in bot.logs)
    # The bot stays active until its unresolved TP is retired.
    assert crud.get_active_for_symbol(bot.pair).id == bot.id


def test_delayed_client_id_lookup_keeps_the_original_new_order(native_order):
    position, deal, crud = native_order
    api = deal.kucoin_futures_api
    api.place_futures_stop_limit_order.side_effect = TimeoutError("response lost")
    deal.place_take_profit(10)
    pending = deal.active_bot.orders[-1].model_copy(deep=True)
    api.get_order.by_client_oid.return_value = None

    position.order_updates()
    position.order_updates()

    saved = crud.get_one(bot_id=str(deal.active_bot.id)).orders[-1]
    assert saved.order_id == pending.order_id
    assert saved.client_oid == pending.client_oid
    assert saved.requested_qty == 10
    assert saved.status == OrderStatus.NEW
    api.place_futures_stop_limit_order.assert_called_once()


@pytest.mark.parametrize("deal_type", [DealType.stop_loss, DealType.take_profit])
def test_order_updates_confirms_native_new_order_fill_and_completes_the_bot(
    native_order, deal_type
):
    position, deal, crud = native_order
    bot = deal.active_bot
    bot.orders.append(
        _take_profit_row(order_id=f"native-{bot.id}", deal_type=deal_type)
    )
    crud.save(bot)
    api = deal.kucoin_futures_api
    api.get_position.return_value = None
    api.get_order.by_id = Mock(
        return_value=_exchange_order(
            f"native-{bot.id}",
            status=OrderStatus.FILLED,
            filled_size=10,
            avg_price=105,
            price=105,
            size=10,
            is_active=False,
        )
    )

    position.order_updates()

    saved = BotModel.dump_from_table(crud.get_one(bot_id=str(bot.id)))
    assert saved.status == Status.completed
    assert saved.orders[-1].status == OrderStatus.FILLED
    assert saved.deal.closing_qty == 10
    assert saved.deal.closing_price == 105
