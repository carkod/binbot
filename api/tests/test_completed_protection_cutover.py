from unittest.mock import Mock

import pytest
from kucoin_universal_sdk.generate.futures.order import (
    GetOrderByOrderIdResp,
    GetOrderListResp,
    GetStopOrderListItems,
)
from pybinbot import BotModel, DealModel, DealType, MarketType, OrderStatus, Status

from api.maintenance.retire_completed_protection import retire_completed_protection
from tests.test_kucoin_futures_take_profit import _not_found, _take_profit_row


@pytest.fixture
def cutover():
    bot = BotModel(
        pair="TESTUSDTM",
        status=Status.completed,
        market_type=MarketType.FUTURES,
        deal=DealModel(closing_qty=10, closing_price=99, current_position_qty=0),
        orders=[
            _take_profit_row(
                order_id="old-stop",
                client_oid="old-client",
                deal_type=DealType.stop_loss,
            )
        ],
    )
    api = Mock()
    api.get_all_stop_loss_orders.return_value = []
    api.futures_order_api.get_order_list.return_value = GetOrderListResp(
        items=[], total_page=1
    )
    api.get_order_execution.return_value = (0, 0, 0)
    controller = Mock()
    return bot, api, controller


def details(*, active=True, order_id="old-stop", client_oid="old-client"):
    return GetOrderByOrderIdResp(
        id=order_id,
        symbol="TESTUSDTM",
        client_oid=client_oid,
        status="open" if active else "done",
        is_active=active,
        cancel_exist=not active,
        filled_size=0,
        avg_deal_price="0",
    )


def test_default_cutover_audits_without_cancelling_or_updating_completed_bots(cutover):
    bot, api, controller = cutover
    before = bot.model_dump()
    api.retrieve_order.return_value = details()

    report = retire_completed_protection(bot, api, controller)

    assert report[0]["state"] == "live"
    assert bot.model_dump() == before
    api.cancel_futures_order.assert_not_called()
    api.batch_cancel_stop_loss_orders.assert_not_called()
    controller.save.assert_not_called()


@pytest.mark.parametrize("native_stop", [True, False])
def test_cutover_cancels_only_the_old_owned_id_and_preserves_completed_accounting(
    cutover, native_stop
):
    bot, api, controller = cutover
    before = bot.deal.model_dump()
    live = [True]
    api.get_all_stop_loss_orders.side_effect = lambda symbol: (
        [
            GetStopOrderListItems(id="current-bot-stop"),
            *([GetStopOrderListItems(id="old-stop")] if live[0] else []),
        ]
        if native_stop
        else []
    )
    api.retrieve_order.side_effect = lambda order_id: details(active=live[0])

    def cancel(ids):
        assert ids == (["old-stop"] if native_stop else "old-stop")
        live[0] = False

    cancellation = (
        api.batch_cancel_stop_loss_orders if native_stop else api.cancel_futures_order
    )
    cancellation.side_effect = cancel
    report = retire_completed_protection(bot, api, controller, apply=True)
    repeated = retire_completed_protection(bot, api, controller, apply=True)

    cancellation.assert_called_once()
    assert report[0]["state"] == "terminal"
    assert report[0]["cancelled"]
    assert repeated == []
    assert bot.orders[0].status == OrderStatus.CANCELED
    assert bot.status == Status.completed
    assert bot.deal.model_dump() == before
    api.cancel_all_futures_orders.assert_not_called()
    controller.save.assert_called_once_with(bot)


def test_cutover_resolves_a_pending_client_identity_before_cancelling(cutover):
    bot, api, controller = cutover
    bot.orders[0].order_id = "pending:old-client"
    api.retrieve_order_by_client_oid.return_value = details()
    api.retrieve_order.return_value = details(active=False)

    report = retire_completed_protection(bot, api, controller, apply=True)

    api.retrieve_order_by_client_oid.assert_called_once_with("old-client")
    api.cancel_futures_order.assert_called_once_with("old-stop")
    assert report[0]["state"] == "terminal"
    assert bot.orders[0].order_id == "old-stop"
    assert bot.orders[0].status == OrderStatus.CANCELED


def test_cutover_checks_all_active_order_pages_before_reporting_an_old_order_absent(
    cutover,
):
    bot, api, controller = cutover
    api.retrieve_order.side_effect = _not_found()
    api.futures_order_api.get_order_list.side_effect = [
        GetOrderListResp(items=[], total_page=2),
        GetOrderListResp(items=[], total_page=2),
    ]

    report = retire_completed_protection(bot, api, controller, apply=True)

    assert report[0]["state"] == "absent"
    assert not report[0]["cancelled"]
    assert api.futures_order_api.get_order_list.call_count == 2
    api.get_order_execution.assert_called_once_with("old-stop")
    # Absence proves no outstanding order; it cannot invent historical status.
    assert bot.orders[0].status == OrderStatus.NEW
    api.cancel_futures_order.assert_not_called()


def test_cutover_reports_uncertain_or_mismatched_exchange_state_without_cancelling(
    cutover,
):
    bot, api, controller = cutover
    api.retrieve_order.return_value = details(client_oid="current-bot-client")

    report = retire_completed_protection(bot, api, controller, apply=True)

    assert report[0]["state"] == "unresolved"
    assert bot.orders[0].status == OrderStatus.NEW
    api.cancel_futures_order.assert_not_called()
    api.batch_cancel_stop_loss_orders.assert_not_called()


@pytest.mark.parametrize("status", [Status.active, Status.pending])
def test_cutover_refuses_bots_whose_trades_are_still_running(cutover, status):
    bot, api, controller = cutover
    bot.status = status
    with pytest.raises(ValueError, match="completed futures"):
        retire_completed_protection(bot, api, controller, apply=True)
