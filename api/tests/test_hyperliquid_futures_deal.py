"""The futures deal on a Hyperliquid contract.

Hyperliquid sizes in fractions of a coin, refuses orders under 10 USDC and
rounds prices to five significant figures. The deal is the same class as on
KuCoin; these tests cover only what the contract changes.
"""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest
from pybinbot import (
    BinbotErrors,
    BotModel,
    ContractSpec,
    DealModel,
    DealType,
    ExchangeId,
    ExchangeOrder,
    Fill,
    FuturesBalance,
    FuturesPosition,
    MarketType,
    OrderBase,
    OrderModel,
    OrderSide,
    OrderStatus,
    Position,
    ProtectiveOrder,
    Status,
    StopDirection,
)

from api.exchange_apis.kucoin.deals.base import KucoinBaseBalance
from api.deals.futures.futures_deal import FuturesPositionDeal
from api.deals.futures.utils import trailing_armed

# BTC on Hyperliquid: 5 size decimals, so one decimal of price.
BTC = ContractSpec(
    symbol="BTC",
    settle_currency="USDC",
    multiplier=1,
    lot_size=0.00001,
    min_size=0.00001,
    tick_size=0.1,
    price_significant_figures=5,
    min_notional=10,
    max_leverage=40,
)


class FakeHyperliquid:
    exchange_id = ExchangeId.HYPERLIQUID

    def __init__(self) -> None:
        self.position: FuturesPosition | None = None
        self.stops: list[ProtectiveOrder] = []
        self.place_futures_stop_limit_order = Mock()

    def get_contract_spec(self, symbol: str) -> ContractSpec:
        return BTC

    def get_position(self, symbol: str) -> FuturesPosition | None:
        return self.position

    def list_protective_orders(self, symbol: str) -> list[ProtectiveOrder]:
        return self.stops


@pytest.fixture
def deal(monkeypatch: pytest.MonkeyPatch) -> Any:
    def base_init(self: Any) -> None:
        self.fiat = "USDC"

    monkeypatch.setattr(KucoinBaseBalance, "__init__", base_init)
    bot = BotModel(
        pair="XBTUSDCM",
        market_type=MarketType.FUTURES,
        position=Position.long,
        fiat_order_size=50,
        futures_leverage=2,
        stop_loss=0.65,
        deal=DealModel(opening_price=98765, opening_qty=0.00101),
    )
    symbols = SimpleNamespace(
        get_symbol=lambda pair: SimpleNamespace(
            symbol="BTC", price_precision=1, qty_precision=5, futures_leverage=2
        )
    )
    controller = SimpleNamespace(save=Mock(), update_logs=Mock())
    return FuturesPositionDeal(
        bot=bot,
        futures_api=cast(Any, FakeHyperliquid()),
        controller=cast(Any, controller),
        symbols_crud=cast(Any, symbols),
        interval_ms=900_000,
    )


def test_the_deal_trades_the_hyperliquid_name_of_the_contract(deal: Any) -> None:
    assert deal.exchange_symbol == "BTC"


def test_margin_sizing_buys_fractional_lots(deal: Any) -> None:
    # 50 USDC of margin at 2x buys 100 USDC of BTC: 0.0010125 BTC, rounded
    # down to the 0.00001 lot.
    assert deal.calculate_contracts(50, 98765) == pytest.approx(0.00101)


def test_an_order_below_the_ten_usdc_minimum_is_refused(deal: Any) -> None:
    deal.active_bot.fiat_order_size = 4

    with pytest.raises(BinbotErrors, match="below the exchange minimum"):
        deal.size_entry_contracts(1_000, 98765)


def test_the_price_step_grows_with_the_price(deal: Any) -> None:
    # Five significant figures: a step of 1 at 98,765 and 0.1 at 9,876.5.
    # BTC also allows one decimal at most, so the step never drops below 0.1.
    assert deal.tick_at(98765) == 1
    assert deal.tick_at(9876.5) == pytest.approx(0.1)
    assert deal.tick_at(987.65) == pytest.approx(0.1)


def test_a_stop_rounded_by_hyperliquid_is_adopted_not_placed_again(deal: Any) -> None:
    api = deal.futures_api
    api.position = FuturesPosition(
        symbol="BTC", side=Position.long, quantity=0.00101, entry_price=98765
    )
    # Binbot's stop is 98123.4; Hyperliquid keeps five figures: 98123.
    deal.active_bot.deal.stop_loss_price = 98123.4
    api.stops = [
        ProtectiveOrder(
            order_id="hl-1",
            client_oid="0x" + "a" * 32,
            symbol="BTC",
            side=OrderSide.sell,
            size=0.00101,
            trigger_price=98123,
            trigger_direction=StopDirection.down,
            limit_price=97632,
            reduce_only=True,
        )
    ]

    deal.place_stop_loss()

    api.place_futures_stop_limit_order.assert_not_called()
    assert [order.order_id for order in deal.active_bot.orders] == ["hl-1"]


def test_a_position_that_hyperliquid_settles_completes_the_bot(deal: Any) -> None:
    """A halted xyz market, a delisting or a liquidation closes the position
    with an order that binbot did not place, and cancels its triggers."""
    api = deal.futures_api
    bot = deal.active_bot
    bot.status = Status.active
    bot.deal.current_position_qty = 0.00101
    bot.orders.append(
        OrderModel(
            order_id="11",
            order_type="limit",
            time_in_force="GTC",
            pair="BTC",
            timestamp=1,
            order_side="sell",
            qty=0,
            price=98123,
            requested_qty=0.00101,
            status=OrderStatus.NEW,
            deal_type=DealType.stop_loss,
        )
    )
    api.list_fills = Mock(
        return_value=[
            Fill(
                order_id="99",
                trade_id="1",
                symbol="BTC",
                side=OrderSide.sell,
                size=0.00101,
                price=97000,
                time=2,
            )
        ]
    )
    api.get_order = Mock(
        return_value=ExchangeOrder(
            order_id="11",
            symbol="BTC",
            side=OrderSide.sell,
            order_type="limit",
            status=OrderStatus.CANCELED,
            size=0.00101,
            is_active=False,
        )
    )

    bot.exchange_id = ExchangeId.HYPERLIQUID
    api.get_balance = Mock(
        return_value=FuturesBalance(currency="USDC", available=13.5, equity=13.5)
    )

    result = deal.backfill_position_from_fills()

    logs = " ".join(result.logs)
    assert "Closing fill under order 99 (no order of this bot)" in logs
    assert "stop_loss=11" in logs
    assert "Balance after the close: available=13.5" in logs
    assert result.status == Status.completed
    assert result.deal.closing_price == 97000
    assert result.deal.closing_qty == pytest.approx(0.00101)
    # An exchange close must never open the opposite trade.
    assert result.deal.recovery_cancelled
    assert [(order.deal_type, order.status) for order in result.orders] == [
        (DealType.stop_loss, OrderStatus.CANCELED),
        (DealType.panic_close, OrderStatus.FILLED),
    ]


def armed_deal(deal: Any, position: Position) -> tuple[Any, float]:
    """A filled 100.0 entry whose trail has locked 4% of profit."""
    short = position == Position.short
    locked = 96.0 if short else 104.0
    exit_side = OrderSide.buy if short else OrderSide.sell
    api = deal.futures_api
    bot = deal.active_bot
    bot.position = position
    bot.status = Status.active
    bot.trailing = True
    bot.trailing_profit = 3
    bot.trailing_deviation = 2
    bot.deal.opening_price = 100
    bot.deal.current_position_qty = 0.5
    bot.deal.stop_loss_price = locked
    bot.orders = [
        OrderModel(
            order_id=order_id,
            order_type="limit",
            time_in_force="GTC",
            pair="BTC",
            timestamp=1,
            order_side=side,
            qty=0.5,
            price=price,
            stop_price=stop_price,
            requested_qty=0.5,
            status=status,
            deal_type=deal_type,
        )
        for order_id, side, price, stop_price, status, deal_type in (
            ("1", "buy", 100, 0, OrderStatus.FILLED, DealType.base_order),
            (
                "2",
                exit_side.value,
                0,
                locked,
                OrderStatus.NEW,
                DealType.trailing_profit,
            ),
        )
    ]
    bot.orders[1].qty = 0
    api.position = FuturesPosition(
        symbol="BTC", side=position, quantity=0.5, entry_price=100
    )
    api.stops = [
        ProtectiveOrder(
            order_id="2",
            symbol="BTC",
            side=exit_side,
            size=0.5,
            trigger_price=locked,
            trigger_direction=StopDirection.up if short else StopDirection.down,
            reduce_only=True,
        )
    ]
    # The price has not moved past the locked stop's 2% deviation.
    api.get_ticker_price = Mock(return_value=95.0 if short else 105.0)
    api.get_order = Mock(return_value=None)
    api.get_order_execution = Mock(return_value=(0, 0, 0))

    def cancel(symbol: str, order_ids: list[str]) -> list[str]:
        api.stops = [stop for stop in api.stops if stop.order_id not in order_ids]
        return order_ids

    api.cancel_protective_orders = Mock(side_effect=cancel)
    api.place_futures_stop_limit_order.return_value = OrderBase(
        order_id="3",
        order_type="limit",
        time_in_force="GTC",
        pair="BTC",
        timestamp=2,
        order_side=exit_side.value,
        qty=0,
        price=0,
        status=OrderStatus.NEW,
        deal_type=DealType.trailing_profit,
    )
    return api, locked


@pytest.mark.parametrize("position", [Position.long, Position.short])
@pytest.mark.parametrize("field, value", [("stop_loss", 5), ("trailing_deviation", 4)])
def test_a_deal_update_keeps_the_locked_stop_on_the_exchange(
    deal: Any, position: Position, field: str, value: float
) -> None:
    api, locked = armed_deal(deal, position)
    setattr(deal.active_bot, field, value)

    result = deal.open_deal()

    assert result.deal.stop_loss_price == locked
    api.cancel_protective_orders.assert_not_called()
    api.place_futures_stop_limit_order.assert_not_called()


@pytest.mark.parametrize(
    "position, tightened", [(Position.long, 104.4), (Position.short, 95.5)]
)
def test_a_tighter_deviation_moves_the_locked_stop_on_the_exchange(
    deal: Any, position: Position, tightened: float
) -> None:
    api, _ = armed_deal(deal, position)
    deal.active_bot.trailing_deviation = 0.5

    result = deal.open_deal()

    assert result.deal.stop_loss_price == tightened
    api.cancel_protective_orders.assert_called_once_with("BTC", ["2"])
    placed = api.place_futures_stop_limit_order.call_args.kwargs
    assert placed["stop_price"] == tightened
    # The saved next trigger is 3% past the tightened stop, not the old one.
    assert result.deal.trailing_profit_price == (
        107.5 if position == Position.long else 92.6
    )


@pytest.mark.parametrize("position", [Position.long, Position.short])
def test_switching_trailing_off_keeps_the_locked_stop(
    deal: Any, position: Position
) -> None:
    api, locked = armed_deal(deal, position)
    deal.active_bot.trailing = False
    deal.active_bot.take_profit = 10

    result = deal.open_deal()

    assert result.deal.stop_loss_price == locked
    api.cancel_protective_orders.assert_not_called()
    # Only the fixed take profit is added.
    api.place_futures_stop_limit_order.assert_called_once()


@pytest.mark.parametrize("position", [Position.long, Position.short])
def test_only_a_stop_past_the_fill_is_an_armed_trail(
    deal: Any, position: Position
) -> None:
    direction = -1 if position == Position.short else 1
    bot = deal.active_bot
    bot.position = position
    bot.deal.opening_price = 100

    for stop, armed in ((0, False), (100 - direction, False), (100 + direction, True)):
        bot.deal.stop_loss_price = stop
        assert trailing_armed(bot) is armed


def test_a_closed_bot_records_the_fees_of_its_own_fills(deal: Any) -> None:
    """Hyperliquid positions report no commission."""
    api = deal.futures_api
    bot = deal.active_bot
    bot.exchange_id = ExchangeId.HYPERLIQUID
    bot.status = Status.active
    bot.deal.current_position_qty = 0
    bot.deal.closing_qty = 0.00101
    for order_id, deal_type, side in (
        ("10", DealType.base_order, "buy"),
        ("11", DealType.stop_loss, "sell"),
    ):
        bot.orders.append(
            OrderModel(
                order_id=order_id,
                order_type="limit",
                time_in_force="GTC",
                pair="BTC",
                timestamp=100_000,
                order_side=side,
                qty=0.00101,
                price=98000,
                status=OrderStatus.FILLED,
                deal_type=deal_type,
            )
        )
    api.list_fills = Mock(
        return_value=[
            Fill(
                order_id=order_id,
                trade_id=trade_id,
                symbol="BTC",
                side=OrderSide.sell,
                size=0.0005,
                price=98000,
                fee=fee,
                time=100_001,
            )
            # The last fill belongs to another order on the same market.
            for order_id, trade_id, fee in (
                ("10", "1", 0.011),
                ("11", "2", 0.012),
                ("99", "3", 5.0),
            )
        ]
    )

    assert deal.finalize_close()

    assert bot.status == Status.completed
    assert bot.deal.total_commissions == pytest.approx(0.023)
    api.list_fills.assert_called_once_with("BTC", start_at=40_000)


def test_a_bot_stays_open_until_its_fees_are_read(deal: Any) -> None:
    """A completed bot is never read again, so a failed lookup must be retried."""
    api = deal.futures_api
    bot = deal.active_bot
    bot.exchange_id = ExchangeId.HYPERLIQUID
    bot.status = Status.active
    bot.deal.current_position_qty = 0
    bot.deal.closing_qty = 0.00101
    bot.orders.append(
        OrderModel(
            order_id="11",
            order_type="limit",
            time_in_force="GTC",
            pair="BTC",
            timestamp=100_000,
            order_side="sell",
            qty=0.00101,
            price=98000,
            status=OrderStatus.FILLED,
            deal_type=DealType.stop_loss,
        )
    )
    fill = Fill(
        order_id="11",
        trade_id="1",
        symbol="BTC",
        side=OrderSide.sell,
        size=0.00101,
        price=98000,
        fee=0.012,
        time=100_001,
    )
    api.list_fills = Mock(side_effect=[TimeoutError("timed out"), [fill]])

    assert not deal.finalize_close()
    assert bot.status == Status.active

    assert deal.finalize_close()
    assert bot.status == Status.completed
    assert bot.deal.total_commissions == pytest.approx(0.012)
    api.place_futures_stop_limit_order.assert_not_called()
