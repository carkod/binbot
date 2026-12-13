from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest
from kucoin_universal_sdk.generate.futures.order.model_get_order_by_order_id_resp import (
    GetOrderByOrderIdResp,
)
from pybinbot import DealType, ExchangeId, OrderStatus, Status

from tests.test_kucoin_futures_take_profit import (
    _placed_response,
    _take_profit_deal,
    _take_profit_row,
)
from streaming.futures_position import FuturesPosition


@pytest.fixture
def protection(monkeypatch):
    monkeypatch.setattr(FuturesPosition, "_missing_protection_retry_after_ms", {})
    now_ms = [100_000]
    monkeypatch.setattr(
        "streaming.futures_position.datetime",
        SimpleNamespace(now=lambda: datetime.fromtimestamp(now_ms[0] / 1000)),
    )
    deal = _take_profit_deal()
    deal.controller = Mock()
    position = cast(Any, FuturesPosition.__new__(FuturesPosition))
    position.execution = deal
    position.base_streaming = SimpleNamespace(exchange=ExchangeId.KUCOIN)
    return position, deal, now_ms


def test_streaming_places_stop_loss_before_missing_fixed_take_profit(protection):
    position, deal, _ = protection
    submissions = []
    deal.place_stop_loss = Mock(side_effect=lambda: submissions.append("stop_loss"))

    def place(**kwargs):
        submissions.append("take_profit")
        return _placed_response()

    deal.kucoin_futures_api.place_futures_order = Mock(side_effect=place)

    position.order_updates()

    assert submissions == ["stop_loss", "take_profit"]
    assert deal.active_bot.orders[0].deal_type == DealType.take_profit
    assert deal.active_bot.orders[0].requested_qty == 10
    assert deal.active_bot.orders[0].stop_price == 102.4


def test_failed_take_profit_retries_after_cooldown_with_the_same_client_id(protection):
    position, deal, now_ms = protection
    deal.active_bot.stop_loss = 0
    api = deal.kucoin_futures_api
    api.place_futures_order = Mock(side_effect=TimeoutError("lost acknowledgement"))

    position.order_updates()
    first_client_id = api.place_futures_order.call_args.kwargs["client_oid"]
    assert any(
        "Failed to place missing take profit" in log for log in deal.active_bot.logs
    )

    # Streaming constructs a fresh position handler each tick; cooldowns survive it.
    next_tick = FuturesPosition.__new__(FuturesPosition)
    next_tick.execution = deal
    next_tick.base_streaming = position.base_streaming
    now_ms[0] += 59_999
    next_tick.order_updates()
    api.place_futures_order.assert_called_once()

    now_ms[0] += 1
    api.place_futures_order.side_effect = None
    api.place_futures_order.return_value = _placed_response()
    next_tick.order_updates()

    assert api.place_futures_order.call_count == 2
    assert api.place_futures_order.call_args.kwargs["client_oid"] == first_client_id
    assert deal.active_bot.orders[0].status == OrderStatus.NEW


def test_take_profit_is_attempted_after_a_failed_stop_loss_and_has_its_own_cooldown(
    protection,
):
    position, deal, now_ms = protection
    deal.place_stop_loss = Mock(side_effect=TimeoutError("stop unavailable"))
    deal.reconcile_take_profit = Mock(
        side_effect=TimeoutError("take profit unavailable")
    )

    position.order_updates()

    deal.place_stop_loss.assert_called_once()
    deal.reconcile_take_profit.assert_called_once()
    deal.active_bot.stop_loss = 0
    now_ms[0] += 30_000
    position.order_updates()
    deal.reconcile_take_profit.assert_called_once()
    now_ms[0] += 30_000
    position.order_updates()
    assert deal.reconcile_take_profit.call_count == 2


def test_take_profit_retry_adopts_a_lost_acknowledgement_without_another_submission(
    protection,
):
    position, deal, now_ms = protection
    deal.active_bot.stop_loss = 0
    api = deal.kucoin_futures_api
    api.place_futures_order = Mock(side_effect=TimeoutError("lost acknowledgement"))
    position.order_updates()
    client_id = api.place_futures_order.call_args.kwargs["client_oid"]

    now_ms[0] += 60_000
    api.retrieve_order_by_client_oid.side_effect = None
    api.retrieve_order_by_client_oid.return_value = GetOrderByOrderIdResp(
        id="tp-lost", status="open", filled_size=0, avg_deal_price="0", created_at=1
    )
    position.order_updates()

    api.place_futures_order.assert_called_once()
    assert deal.active_bot.orders[0].order_id == "tp-lost"
    assert deal.active_bot.orders[0].client_oid == client_id


def test_live_stop_loss_does_not_prevent_backfilling_take_profit(protection):
    position, deal, _ = protection
    deal.active_bot.orders = [
        _take_profit_row(deal_type=DealType.stop_loss, stop_price=98)
    ]
    deal.place_stop_loss = Mock()
    deal.kucoin_futures_api.place_futures_order = Mock(return_value=_placed_response())

    position.backfill_missing_protection()

    deal.place_stop_loss.assert_not_called()
    deal.kucoin_futures_api.place_futures_order.assert_called_once()


@pytest.mark.parametrize(
    "remark", ["Order manually canceled.", "Insufficient position size"]
)
def test_canceled_take_profit_is_replaced_after_fill_reconciliation(protection, remark):
    position, deal, now_ms = protection
    deal.active_bot.stop_loss = 0
    created_at = now_ms[0] if "size" in remark else 1
    deal.active_bot.orders = [_take_profit_row(timestamp=created_at)]
    api = deal.kucoin_futures_api
    api.retrieve_order = Mock(
        return_value=GetOrderByOrderIdResp(
            status="done",
            filled_size=0,
            avg_deal_price="0",
            created_at=created_at,
            cancel_exist=True,
            price="102.4",
            remark=remark,
        )
    )
    api.get_order_execution = Mock(return_value=(0, 0, 0))
    api.place_futures_order = Mock(return_value=_placed_response(order_id="tp-2"))
    position.base_streaming.kucoin_futures_api = api
    position.base_streaming.interval = SimpleNamespace(get_ms=lambda: 900_000)
    position.price_precision = 2
    position.qty_precision = 0

    position.order_updates()

    assert deal.active_bot.orders[0].status == OrderStatus.CANCELED
    assert deal.active_bot.orders[1].order_id == "tp-2"
    assert deal.active_bot.orders[1].requested_qty == 10


@pytest.mark.parametrize(
    "status", [OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED]
)
def test_existing_take_profit_is_left_to_fill_reconciliation(protection, status):
    position, deal, _ = protection
    deal.active_bot.stop_loss = 0
    deal.active_bot.orders = [
        _take_profit_row(status=status, qty=10 if status == OrderStatus.FILLED else 0)
    ]
    deal.reconcile_take_profit = Mock()

    position.backfill_missing_protection()

    deal.reconcile_take_profit.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [("trailing", True), ("take_profit", 0), ("status", Status.completed)],
)
def test_fixed_take_profit_retry_requires_an_eligible_active_bot(
    protection, field, value
):
    position, deal, _ = protection
    deal.active_bot.stop_loss = 0
    setattr(deal.active_bot, field, value)
    deal.reconcile_take_profit = Mock()

    position.backfill_missing_protection()

    deal.reconcile_take_profit.assert_not_called()


def test_recently_rejected_take_profit_waits_for_retry_cooldown(protection):
    position, deal, now_ms = protection
    deal.active_bot.stop_loss = 0
    deal.active_bot.orders = [
        _take_profit_row(status=OrderStatus.REJECTED, timestamp=now_ms[0])
    ]
    deal.reconcile_take_profit = Mock()

    position.backfill_missing_protection()
    deal.reconcile_take_profit.assert_not_called()
    now_ms[0] += 60_000
    position.backfill_missing_protection()
    deal.reconcile_take_profit.assert_called_once()
