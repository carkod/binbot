"""What KuCoin receives from the futures deal flows.

Each flow runs the real deal code against a real pybinbot KucoinFutures whose
SDK services are faked (see kucoin_sdk_harness). The expected requests were
recorded from the code before Phase 3 moved it onto the exchange-neutral
protocol. They must not change: a different request here is a behaviour
change on KuCoin, not a refactor.
"""

from types import SimpleNamespace
from typing import Any, cast

import pytest
from pybinbot import (
    BinbotErrors,
    BotModel,
    DealModel,
    DealType,
    ExchangeId,
    MarketType,
    OrderModel,
    OrderStatus,
    Position,
    Status,
)

from api.exchange_apis.kucoin.deals.base import KucoinBaseBalance
from api.exchange_apis.kucoin.futures.futures_deal import KucoinPositionDeal
from streaming.futures_position import FuturesPosition
from tests.kucoin_sdk_harness import NOW_MS, SYMBOL, FakeKucoinSdk, kucoin_client

SIDES = {Position.long: ("buy", "sell"), Position.short: ("sell", "buy")}


class RecordingController:
    """The bot controller without a database: saves are kept in memory."""

    def __init__(self) -> None:
        self.saved: list[BotModel] = []

    def save(self, data: BotModel) -> BotModel:
        self.saved.append(data.model_copy(deep=True))
        return data

    def update_order(self, order: OrderModel) -> OrderModel:
        return order

    def update_logs(
        self, log_message: str | None = None, bot: BotModel | None = None
    ) -> BotModel | None:
        if bot is not None and log_message is not None:
            bot.add_log(log_message)
        return bot


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pybinbot.apis.kucoin.futures.sleep", lambda seconds: None)
    monkeypatch.setattr(
        "api.exchange_apis.kucoin.futures.order_execution.sleep",
        lambda seconds: None,
    )

    def base_init(self: Any) -> None:
        # KucoinBaseBalance without config, database or spot client.
        self.fiat = "USDT"

    monkeypatch.setattr(KucoinBaseBalance, "__init__", base_init)


def filled_deal(sdk: FakeKucoinSdk, position: Position = Position.long) -> Any:
    """A bot whose 10-contract entry filled at 100, built the way streaming
    builds it, on a real KucoinFutures."""
    entry_side, _ = SIDES[position]
    sdk.position_qty = 10 if position == Position.long else -10
    bot = BotModel(
        pair=SYMBOL,
        market_type=MarketType.FUTURES,
        position=position,
        status=Status.pending,
        fiat_order_size=500,
        futures_leverage=2,
        stop_loss=2,
        take_profit=2.4,
        trailing=False,
        deal=DealModel(
            opening_price=100,
            opening_qty=10,
            current_position_qty=10,
            opening_timestamp=1,
        ),
        orders=[
            OrderModel(
                order_id="entry",
                pair=SYMBOL,
                order_type="limit",
                time_in_force="GTC",
                order_side=entry_side,
                price=100,
                qty=10,
                requested_qty=10,
                timestamp=1,
                status=OrderStatus.FILLED,
                deal_type=DealType.base_order,
            )
        ],
    )
    symbols = SimpleNamespace(
        get_symbol=lambda pair: SimpleNamespace(
            symbol=SYMBOL, price_precision=2, qty_precision=0, futures_leverage=2
        )
    )
    return KucoinPositionDeal(
        bot=bot,
        kucoin_futures_api=kucoin_client(sdk),
        controller=cast(Any, RecordingController()),
        symbols_crud=cast(Any, symbols),
        interval_ms=900_000,
    )


def margin_mode() -> tuple[str, dict[str, Any]]:
    return ("switch_margin_mode", {"symbol": SYMBOL, "marginMode": "ISOLATED"})


def add_order(
    oid: str, side: str, order_type: str, size: int, **fields: Any
) -> tuple[str, dict[str, Any]]:
    """An add_order body as KuCoin receives it, with the SDK's defaults."""
    body: dict[str, Any] = {
        "clientOid": oid,
        "side": side,
        "symbol": SYMBOL,
        "leverage": 2,
        "type": order_type,
        "reduceOnly": True,
        "closeOrder": False,
        "forceHold": False,
        "marginMode": "ISOLATED",
        "size": size,
        "timeInForce": "GTC",
        "postOnly": False,
        "hidden": False,
        "iceberg": False,
    }
    body.update(fields)
    return ("add_order", body)


def stop_limit(
    oid: str, side: str, stop: str, stop_price: str, price: str
) -> tuple[str, dict[str, Any]]:
    return add_order(
        oid,
        side,
        "limit",
        10,
        stop=stop,
        stopPriceType="TP",
        stopPrice=stop_price,
        price=price,
    )


def orders(bot: BotModel) -> list[tuple[Any, ...]]:
    return [
        (str(order.order_id), order.deal_type, order.status, order.qty, order.price)
        for order in bot.orders
    ]


def stop_id(deal: Any) -> str:
    return next(
        str(order.order_id)
        for order in deal.active_bot.orders
        if order.deal_type == DealType.stop_loss
    )


ENTRY = ("entry", DealType.base_order, OrderStatus.FILLED, 10, 100)


@pytest.mark.parametrize(
    "position,stop,take_profit",
    [
        (
            Position.long,
            stop_limit("oid-1", "sell", "down", "98.0", "97.51"),
            stop_limit("oid-2", "sell", "up", "102.4", "102.4"),
        ),
        (
            Position.short,
            stop_limit("oid-1", "buy", "up", "102.0", "102.51"),
            stop_limit("oid-2", "buy", "down", "97.6", "97.6"),
        ),
    ],
)
def test_a_filled_entry_gets_a_native_stop_and_take_profit(
    position: Position, stop: Any, take_profit: Any
) -> None:
    sdk = FakeKucoinSdk()
    deal = filled_deal(sdk, position)

    bot = deal.open_deal()

    assert sdk.writes() == [margin_mode(), stop, margin_mode(), take_profit]
    assert bot.status == Status.active
    assert orders(bot) == [
        ENTRY,
        ("kc-1", DealType.stop_loss, OrderStatus.NEW, 0, 0),
        ("kc-2", DealType.take_profit, OrderStatus.NEW, 0, 0),
    ]
    assert bot.deal.conditional_close_order is not None
    assert bot.deal.conditional_close_order.order_id == "kc-1"


def test_a_tighter_stop_cancels_and_replaces_the_resting_stop() -> None:
    sdk = FakeKucoinSdk()
    deal = filled_deal(sdk)
    deal.open_deal()
    sdk.requests.clear()
    deal.STOP_LOSS_REPLACE_COOLDOWN_MS = 0
    deal.active_bot.stop_loss = 1

    bot = deal.open_deal()

    assert sdk.writes() == [
        ("batch_cancel_orders", {"orderIdsList": ["kc-1"]}),
        margin_mode(),
        stop_limit("oid-1", "sell", "down", "99.0", "98.5"),
    ]
    assert orders(bot) == [
        ENTRY,
        ("kc-1", DealType.stop_loss, OrderStatus.CANCELED, 0, 0),
        ("kc-2", DealType.take_profit, OrderStatus.NEW, 0, 0),
        ("kc-3", DealType.stop_loss, OrderStatus.NEW, 0, 0),
    ]


CANCEL_PROTECTION = [
    ("batch_cancel_orders", {"orderIdsList": ["kc-1"]}),
    ("batch_cancel_orders", {"orderIdsList": ["kc-2"]}),
]
CANCELED_PROTECTION = [
    ("kc-1", DealType.stop_loss, OrderStatus.CANCELED, 0, 0),
    ("kc-2", DealType.take_profit, OrderStatus.CANCELED, 0, 0),
]


def test_panic_close_cancels_protection_and_crosses_the_spread() -> None:
    sdk = FakeKucoinSdk()
    deal = filled_deal(sdk)
    deal.open_deal()
    sdk.requests.clear()

    bot = deal.close_all()

    # The book's best bid is 99.99: the IOC sells one tick below it.
    assert sdk.writes() == [
        *CANCEL_PROTECTION,
        margin_mode(),
        add_order("oid-1", "sell", "limit", 10, price="99.97", timeInForce="IOC"),
    ]
    assert bot.status == Status.completed
    assert (bot.deal.closing_qty, bot.deal.closing_price) == (10, 99.97)
    assert orders(bot) == [
        ENTRY,
        *CANCELED_PROTECTION,
        ("kc-3", DealType.panic_close, OrderStatus.FILLED, 10, 99.97),
    ]


def test_panic_close_sends_the_unfilled_rest_at_market() -> None:
    sdk = FakeKucoinSdk()
    deal = filled_deal(sdk)
    deal.open_deal()
    sdk.requests.clear()
    sdk.ioc_fill_ratio = 0.4

    bot = deal.close_all()

    assert sdk.writes() == [
        *CANCEL_PROTECTION,
        margin_mode(),
        add_order("oid-1", "sell", "limit", 10, price="99.97", timeInForce="IOC"),
        margin_mode(),
        add_order("oid-2", "sell", "market", 6),
    ]
    assert bot.status == Status.completed
    assert bot.deal.closing_qty == 10
    assert bot.deal.closing_price == pytest.approx(99.988)
    assert orders(bot) == [
        ENTRY,
        *CANCELED_PROTECTION,
        ("kc-3", DealType.panic_close, OrderStatus.CANCELED, 4, 99.97),
        ("kc-4", DealType.panic_close, OrderStatus.FILLED, 6, 100),
    ]


def test_market_only_close_skips_the_limit_leg() -> None:
    sdk = FakeKucoinSdk()
    deal = filled_deal(sdk)
    deal.open_deal()
    sdk.requests.clear()

    bot = deal.close_all(market_only=True)

    assert sdk.writes() == [
        *CANCEL_PROTECTION,
        margin_mode(),
        add_order("oid-1", "sell", "market", 10),
    ]
    assert bot.status == Status.completed
    assert (bot.deal.closing_qty, bot.deal.closing_price) == (10, 100)


def test_a_triggered_stop_resting_unfilled_is_cancelled_as_a_normal_order() -> None:
    sdk = FakeKucoinSdk()
    deal = filled_deal(sdk)
    deal.open_deal()
    sdk.trigger_stop(stop_id(deal), fill_qty=0)
    sdk.requests.clear()

    bot = deal.close_all(market_only=True)

    assert sdk.writes() == [
        ("cancel_order_by_id", {"orderId": "kc-1"}),
        ("batch_cancel_orders", {"orderIdsList": ["kc-2"]}),
        margin_mode(),
        add_order("oid-1", "sell", "market", 10),
    ]
    assert bot.status == Status.completed
    assert orders(bot) == [
        ENTRY,
        *CANCELED_PROTECTION,
        ("kc-3", DealType.panic_close, OrderStatus.FILLED, 10, 100),
    ]


def test_a_stop_that_filled_during_its_cancel_blocks_another_exit() -> None:
    sdk = FakeKucoinSdk()
    deal = filled_deal(sdk)
    deal.open_deal()
    sdk.trigger_stop(stop_id(deal))
    sdk.requests.clear()

    with pytest.raises(BinbotErrors, match="filled during cancellation"):
        deal.close_all()

    assert sdk.writes() == []


def test_a_close_the_bot_did_not_see_is_rebuilt_from_fill_history() -> None:
    sdk = FakeKucoinSdk()
    deal = filled_deal(sdk)
    deal.open_deal()
    filled_stop = stop_id(deal)
    sdk.trigger_stop(filled_stop)
    # The bot never saw that order: it is a close made outside binbot.
    deal.active_bot.orders = [
        order for order in deal.active_bot.orders if order.order_id != filled_stop
    ]
    deal.active_bot.deal.conditional_close_order = None
    sdk.requests.clear()

    bot = deal.close_all()

    assert sdk.writes() == [("batch_cancel_orders", {"orderIdsList": ["kc-2"]})]
    assert bot.status == Status.completed
    assert (bot.deal.closing_qty, bot.deal.closing_price) == (10, 97.51)
    assert bot.deal.total_commissions == 0.01
    assert bot.deal.recovery_cancelled
    assert orders(bot) == [
        ENTRY,
        ("kc-2", DealType.take_profit, OrderStatus.CANCELED, 0, 0),
        ("kc-1", DealType.panic_close, OrderStatus.FILLED, 10, 97.51),
    ]


def test_a_lost_stop_acknowledgement_is_adopted_not_resent() -> None:
    sdk = FakeKucoinSdk()
    deal = filled_deal(sdk)
    deal.open_deal()
    lost = stop_id(deal)
    deal.active_bot.orders = [
        order for order in deal.active_bot.orders if order.order_id != lost
    ]
    intent = deal.active_bot.deal.conditional_close_order
    intent.order_id = None
    sdk.requests.clear()

    bot = deal.open_deal()

    assert sdk.writes() == []
    assert intent.order_id == "kc-1"
    assert orders(bot) == [
        ENTRY,
        ("kc-2", DealType.take_profit, OrderStatus.NEW, 0, 0),
        ("kc-1", DealType.stop_loss, OrderStatus.NEW, 0, 0),
    ]


def test_entry_is_a_post_only_limit_with_a_persisted_client_id() -> None:
    sdk = FakeKucoinSdk()
    deal = filled_deal(sdk)
    deal.active_bot.orders = []

    order = deal.submit_entry_order(10, 99.5, post_only=True)

    assert sdk.writes() == [
        margin_mode(),
        add_order(
            "oid-1",
            "buy",
            "limit",
            10,
            price="99.5",
            reduceOnly=False,
            postOnly=True,
        ),
    ]
    sent = next(body for endpoint, body in sdk.requests if endpoint == "add_order")
    assert sent["clientOid"] == deal.active_bot.deal.entry_client_oid
    assert (order.order_id, order.status, order.qty) == ("kc-1", OrderStatus.NEW, 0)

    restored, contracts, limit_price = deal.restore_entry_order(sent["clientOid"])

    assert (restored.order_id, contracts, limit_price) == ("kc-1", 10, 99.5)


def test_a_trailing_stop_replaces_the_stop_and_then_ratchets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "api.exchange_apis.kucoin.futures.stop_loss.TRAILING_STOP_REPLACE_COOLDOWN_MS",
        0,
    )
    sdk = FakeKucoinSdk()
    deal = filled_deal(sdk)
    deal.open_deal()
    sdk.requests.clear()
    deal.STOP_LOSS_REPLACE_COOLDOWN_MS = 0
    bot = deal.active_bot
    bot.trailing = True
    bot.trailing_profit = 2
    bot.trailing_deviation = 1
    bot.deal.trailing_stop_loss_price = 101.0

    deal.place_trailing_stop_loss()

    assert sdk.writes() == [
        ("batch_cancel_orders", {"orderIdsList": ["kc-1"]}),
        margin_mode(),
        stop_limit("oid-1", "sell", "down", "101.0", "100.49"),
    ]
    sdk.requests.clear()
    bot.deal.trailing_stop_loss_price = 102.0

    deal.reconcile_trailing_stop_loss()

    assert sdk.writes() == [
        ("batch_cancel_orders", {"orderIdsList": ["kc-3"]}),
        margin_mode(),
        stop_limit("oid-1", "sell", "down", "102.0", "101.49"),
    ]
    assert [(order.order_id, order.deal_type, order.status) for order in bot.orders][
        -2:
    ] == [
        ("kc-3", DealType.trailing_profit, OrderStatus.CANCELED),
        ("kc-4", DealType.trailing_profit, OrderStatus.NEW),
    ]


def test_streaming_completes_the_bot_when_its_native_stop_fills() -> None:
    sdk = FakeKucoinSdk()
    deal = filled_deal(sdk)
    deal.open_deal()
    sdk.trigger_stop(stop_id(deal))
    sdk.requests.clear()
    position = cast(Any, FuturesPosition.__new__(FuturesPosition))
    position.execution = deal
    position.base_streaming = SimpleNamespace(
        exchange=ExchangeId.KUCOIN,
        kucoin_futures_api=deal.kucoin_futures_api,
        interval=SimpleNamespace(get_ms=lambda: 900_000),
    )
    position.price_precision = 2
    position.qty_precision = 0

    bot = position.order_updates()

    # Only the take profit is left to retire.
    assert sdk.writes() == [("batch_cancel_orders", {"orderIdsList": ["kc-2"]})]
    assert bot.status == Status.completed
    assert (bot.deal.closing_qty, bot.deal.closing_price) == (10, 97.51)
    assert bot.deal.closing_timestamp == NOW_MS
    assert orders(bot) == [
        ENTRY,
        ("kc-1", DealType.stop_loss, OrderStatus.FILLED, 10, 97.51),
        ("kc-2", DealType.take_profit, OrderStatus.CANCELED, 0, 0),
    ]
