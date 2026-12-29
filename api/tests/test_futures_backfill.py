from types import SimpleNamespace
from unittest.mock import Mock
from typing import cast

import pytest
from pybinbot import (
    BotModel,
    DealType,
    ExchangeId,
    Fill,
    MarketType,
    OrderSide,
    OrderStatus,
    Position,
    RecoveryParams,
    Status,
)
from pybinbot.models.deal import ConditionalCloseOrder

from streaming.lifecycle import Lifecycle
from streaming.base import BaseStreaming
from streaming.futures_position import FuturesPosition
from streaming.market_feed import MarketFeed
from tests.test_kucoin_futures_stop_loss import _exchange_order
from tests.test_kucoin_futures_take_profit import (
    _take_profit_deal,
    _take_profit_row,
)


def fill(
    order_id, trade_id, qty, price, *, side=OrderSide.sell, at=2000, fee=0.01
) -> Fill:
    """One execution as `list_fills` returns it; `at` is in milliseconds."""
    return Fill(
        order_id=order_id,
        trade_id=trade_id,
        symbol="BEATUSDTM",
        order_type="market",
        side=side,
        size=qty,
        price=price,
        fee=fee,
        time=at,
    )


@pytest.mark.parametrize("position,price", [(Position.long, 98), (Position.short, 102)])
@pytest.mark.parametrize("cleanup_complete", [True, False])
def test_manual_exchange_loss_cannot_authorize_recovery(
    position, price, cleanup_complete
):
    deal = _take_profit_deal(position)
    bot = deal.active_bot
    bot.recovery_params = RecoveryParams()
    bot.deal.opening_qty = 10
    bot.deal.current_position_qty = 10
    deal.controller = Mock()
    deal.cleanup_native_protection_after_close = Mock(return_value=cleanup_complete)
    deal.futures_api.list_fills = Mock(
        return_value=[
            fill(
                "manual",
                "manual-fill",
                10,
                price,
                side=OrderSide.sell if position == Position.long else OrderSide.buy,
            )
        ]
    )

    deal.backfill_position_from_fills()
    lifecycle = Lifecycle(
        deal,
        cast(
            BaseStreaming,
            SimpleNamespace(interval=SimpleNamespace(get_ms=lambda: 900000)),
        ),
    )
    lifecycle.exit(price)

    assert bot.deal.recovery_cancelled
    assert bot.orders[-1].deal_type == DealType.panic_close
    assert bot.deal.closing_qty == 10
    assert bot.deal.closing_price == price
    assert bot.status == (Status.completed if cleanup_complete else Status.active)
    deal.controller.complete_with_recovery.assert_not_called()


def test_backfill_updates_each_order_once_and_replaying_it_preserves_quantity_price_and_fees():
    deal = _take_profit_deal()
    bot = deal.active_bot
    bot.orders = [_take_profit_row(order_id="tp", qty=4, price=105, status="FILLED")]
    deal.controller = Mock()
    deal.cleanup_native_protection_after_close = Mock(return_value=True)
    opening = fill(
        "entry", "entry-fill", 10, 100, side=OrderSide.buy, at=1000, fee=0.02
    )
    take_profit = fill("tp", "tp-fill", 4, 105, fee=0.01)
    manual = fill("manual", "manual-fill", 6, 95, at=3000, fee=0.03)
    api = deal.futures_api
    # The take profit fill is reported twice, as on two overlapping pages.
    api.list_fills = Mock(return_value=[opening, take_profit, take_profit, manual])

    deal.backfill_position_from_fills()
    deal.active_bot = BotModel.model_validate(bot.model_dump())
    deal.backfill_position_from_fills()
    saved = deal.active_bot

    assert [order.order_id for order in saved.orders] == ["tp", "manual"]
    assert saved.orders[0].qty == 4
    assert saved.orders[1].qty == 6
    assert saved.deal.closing_qty == 10
    assert saved.deal.closing_price == 99
    assert saved.deal.closing_timestamp == 3000
    assert saved.deal.total_commissions == pytest.approx(0.06)
    assert saved.status == Status.completed
    # Each backfill reads the whole symbol history since the deal opened.
    assert [
        (call.args, call.kwargs["start_at"]) for call in api.list_fills.call_args_list
    ] == [(("BEATUSDTM",), bot.deal.opening_timestamp)] * 2


@pytest.mark.parametrize("from_intent", [False, True])
def test_backfilled_stop_requires_a_matching_owned_order_or_persisted_intent(
    from_intent,
):
    deal = _take_profit_deal()
    bot = deal.active_bot
    bot.recovery_params = RecoveryParams()
    if from_intent:
        bot.deal.conditional_close_order = ConditionalCloseOrder(
            order_id="native-stop",
            client_oid="owned-client",
            requested_qty=10,
            stop_price=98,
        )
    else:
        bot.orders = [
            _take_profit_row(
                order_id="native-stop", deal_type=DealType.stop_loss, requested_qty=10
            )
        ]
    deal.controller = Mock()
    deal.cleanup_native_protection_after_close = Mock(return_value=True)
    deal.futures_api.list_fills = Mock(
        return_value=[fill("native-stop", "stop-fill", 10, 98)]
    )

    deal.backfill_position_from_fills()

    assert bot.orders[-1].deal_type == DealType.stop_loss
    assert bot.orders[-1].status == "FILLED"
    assert bot.status == Status.active
    assert not bot.deal.recovery_cancelled


def test_partial_stop_followed_by_manual_close_retires_the_stop_remainder_without_recovery():
    deal = _take_profit_deal()
    bot = deal.active_bot
    bot.recovery_params = RecoveryParams()
    bot.deal.conditional_close_order = ConditionalCloseOrder(
        order_id="native-stop",
        client_oid="owned-client",
        requested_qty=10,
        stop_price=98,
    )
    deal.controller = Mock()
    deal.futures_api.list_fills = Mock(
        return_value=[
            fill("native-stop", "partial-stop-fill", 4, 98),
            fill("manual", "manual-fill", 6, 97),
        ]
    )

    def cleanup():
        stop = bot.orders[0]
        assert stop.order_id == "native-stop"
        assert stop.status == "PARTIALLY_FILLED"
        assert stop.qty == 4
        stop.status = "CANCELED"
        bot.deal.conditional_close_order = None
        return True

    deal.cleanup_native_protection_after_close = cleanup
    deal.backfill_position_from_fills()

    assert bot.status == Status.completed
    assert bot.deal.closing_qty == 10
    assert bot.deal.closing_price == 97.4
    assert bot.deal.recovery_cancelled


@pytest.mark.parametrize("name", ["terminal", "agent"])
@pytest.mark.parametrize(
    "unresolved",
    ["not-found", "wrong-client", "wrong-contract", "missing-client"],
)
def test_backfill_retries_ambiguous_client_only_stop_before_classifying_its_fill(
    name, unresolved
):
    deal = _take_profit_deal()
    bot = deal.active_bot
    bot.name = name
    bot.recovery_params = RecoveryParams()
    bot.deal.current_position_qty = 10
    bot.deal.conditional_close_order = ConditionalCloseOrder(
        client_oid="owned-client", requested_qty=10, stop_price=98
    )
    deal.controller = Mock()
    deal.cleanup_native_protection_after_close = Mock(return_value=True)
    api = deal.futures_api
    api.list_fills = Mock(return_value=[fill("native-stop", "stop-fill", 10, 98)])
    confirmed = _exchange_order(
        "native-stop", client_oid="owned-client", symbol="BEATUSDTM"
    )
    ambiguous = confirmed.model_copy()
    if unresolved == "wrong-client":
        ambiguous.client_oid = "different-client"
    elif unresolved == "wrong-contract":
        ambiguous.symbol = "OTHERUSDTM"
    elif unresolved == "missing-client":
        ambiguous.client_oid = None
    # None is KuCoin's "order not found".
    api.get_order.by_client_oid = Mock(
        side_effect=[None if unresolved == "not-found" else ambiguous, confirmed]
    )

    deal.backfill_position_from_fills()

    assert bot.status == Status.active
    assert bot.orders == []
    assert not bot.deal.recovery_cancelled
    assert bot.deal.conditional_close_order.order_id is None
    assert bot.deal.closing_qty == 0
    assert bot.deal.current_position_qty == 10
    deal.cleanup_native_protection_after_close.assert_not_called()

    deal.backfill_position_from_fills()

    assert api.get_order.by_client_oid.call_count == 2
    assert bot.orders[0].order_id == "native-stop"
    assert bot.orders[0].deal_type == DealType.stop_loss
    assert bot.orders[0].status == "FILLED"
    assert bot.deal.conditional_close_order.order_id == "native-stop"
    assert not bot.deal.recovery_cancelled
    assert bot.deal.closing_qty == 10
    assert bot.deal.closing_price == 98
    assert bot.status == (Status.completed if name == "agent" else Status.active)


def test_backfilled_stop_is_confirmed_when_hyperliquid_reports_the_id_as_hex():
    """Binbot saves a dashed UUID; Hyperliquid reports 0x and the 32 digits."""
    saved_id = "0c2b8f2e-6a54-4f4a-9d8e-1b7a3c5d9e01"
    reported_id = "0x0c2b8f2e6a544f4a9d8e1b7a3c5d9e01"
    deal = _take_profit_deal()
    bot = deal.active_bot
    bot.recovery_params = RecoveryParams()
    bot.deal.current_position_qty = 10
    bot.deal.conditional_close_order = ConditionalCloseOrder(
        client_oid=saved_id, requested_qty=10, stop_price=98
    )
    deal.controller = Mock()
    deal.cleanup_native_protection_after_close = Mock(return_value=True)
    api = deal.futures_api
    api.list_fills = Mock(return_value=[fill("native-stop", "stop-fill", 10, 98)])
    api.get_order.by_client_oid = Mock(
        return_value=_exchange_order(
            "native-stop", client_oid=reported_id, symbol="BEATUSDTM"
        )
    )

    deal.backfill_position_from_fills()

    # One lookup is enough: the ids name the same order.
    assert api.get_order.by_client_oid.call_count == 1
    assert bot.deal.conditional_close_order.order_id == "native-stop"
    assert bot.orders[0].deal_type == DealType.stop_loss
    assert bot.deal.closing_qty == 10


def _flat_short_deal(monkeypatch, now_ms):
    """A short whose position reads flat, on a clock the test controls."""
    deal = _take_profit_deal(Position.short)
    bot = deal.active_bot
    bot.status = Status.active
    bot.deal.opening_qty = 10
    bot.deal.current_position_qty = 10
    deal.controller = Mock()
    deal.cleanup_native_protection_after_close = Mock(return_value=True)
    deal.futures_api.list_fills = Mock(return_value=[])
    monkeypatch.setattr(
        "api.deals.futures.protective_orders.time", lambda: now_ms[0] / 1000
    )
    return deal


def test_late_closing_fill_completes_the_bot_instead_of_erroring(monkeypatch):
    now_ms = [1_000_000]
    deal = _flat_short_deal(monkeypatch, now_ms)
    bot = deal.active_bot

    deal.backfill_position_from_fills()

    assert bot.status == Status.active
    assert deal.close_fill_missing()

    now_ms[0] += 15_000
    deal.futures_api.list_fills.return_value = [
        fill("manual", "late-fill", 10, 98, side=OrderSide.buy)
    ]
    deal.backfill_position_from_fills()

    assert bot.status == Status.completed
    assert bot.deal.closing_price == 98
    assert not deal.close_fill_missing()


@pytest.mark.parametrize(
    "elapsed_ms,status",
    [
        # Enough searches, but the history has not had a minute to catch up.
        ([0, 15_000, 15_000], Status.active),
        # A minute has passed, but only one repeat search has run.
        ([0, 90_000], Status.active),
        ([0, 30_000, 30_000], Status.error),
    ],
)
def test_bot_errors_only_after_repeated_misses_over_a_minute(
    monkeypatch, elapsed_ms, status
):
    now_ms = [1_000_000]
    deal = _flat_short_deal(monkeypatch, now_ms)

    for elapsed in elapsed_ms:
        now_ms[0] += elapsed
        deal.backfill_position_from_fills()

    assert deal.active_bot.status == status
    assert deal.close_fill_missing() == (status == Status.active)


def test_stop_fill_read_after_a_history_miss_still_starts_recovery(monkeypatch):
    deal = _flat_short_deal(monkeypatch, [1_000_000])
    bot = deal.active_bot
    bot.market_type = MarketType.FUTURES
    bot.deal.base_order_size = 10
    bot.recovery_params = RecoveryParams()
    bot.orders = [
        _take_profit_row(
            order_id="native-stop", deal_type=DealType.stop_loss, order_side="buy"
        )
    ]
    deal.price_precision = 2
    deal.symbol_info = SimpleNamespace(qty_precision=0)
    api = deal.futures_api
    api.get_position = Mock(return_value=None)
    api.get_ticker_price = Mock(return_value=102)
    api.get_order = Mock(
        side_effect=[
            # First tick: the stop still reads as resting.
            _exchange_order("native-stop", side=OrderSide.buy),
            _exchange_order(
                "native-stop",
                status=OrderStatus.FILLED,
                side=OrderSide.buy,
                size=10,
                filled_size=10,
                avg_price=102,
                updated_at=2000,
            ),
        ]
    )
    deal.matching_exchange_fill_timestamp = Mock(return_value=2000)
    monkeypatch.setattr(FuturesPosition, "dataframe_ops", lambda *_, **__: ([], []))
    monkeypatch.setattr(FuturesPosition, "df", None, raising=False)
    monkeypatch.setattr(FuturesPosition, "btc_df", None, raising=False)
    monkeypatch.setattr(FuturesPosition, "build_bb_metrics", lambda _: None)
    lifecycle = Lifecycle(
        deal,
        cast(
            BaseStreaming,
            SimpleNamespace(
                interval=SimpleNamespace(get_ms=lambda: 900000),
                exchange=ExchangeId.KUCOIN,
                futures_api=api,
                market_feed=MarketFeed(hyperliquid=None),
                symbols_crud=SimpleNamespace(get_symbol=lambda _: deal.symbol_info),
            ),
        ),
    )
    recover = Mock(return_value=bot)
    monkeypatch.setattr(lifecycle, "lifecycle_candle_interval", Mock())
    monkeypatch.setattr(lifecycle, "recover_closed_position", recover)

    lifecycle.process_tick()

    assert deal.close_fill_missing()
    recover.assert_not_called()

    lifecycle.process_tick()

    assert bot.deal.closing_qty == 10
    assert not deal.close_fill_missing()
    recover.assert_called_once()
