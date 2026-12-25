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
    ExchangeId,
    FuturesPosition,
    MarketType,
    OrderSide,
    Position,
    ProtectiveOrder,
    StopDirection,
)

from api.exchange_apis.kucoin.deals.base import KucoinBaseBalance
from api.exchange_apis.kucoin.futures.futures_deal import KucoinPositionDeal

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
    return KucoinPositionDeal(
        bot=bot,
        kucoin_futures_api=cast(Any, FakeHyperliquid()),
        controller=cast(Any, controller),
        symbols_crud=cast(Any, symbols),
        interval_ms=900_000,
    )


def test_the_deal_trades_the_hyperliquid_name_of_the_contract(deal: Any) -> None:
    assert deal.kucoin_symbol == "BTC"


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
    api = deal.kucoin_futures_api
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
