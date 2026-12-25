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
