from types import SimpleNamespace

import pytest
from pybinbot import ExchangeId, MarketType, Position

from api.deals.gateway import deal_class
from api.exchange_apis.kucoin.deals.short_deal import KucoinShortDeal
from api.exchange_apis.kucoin.futures.futures_deal import KucoinPositionDeal


def bot(market_type: MarketType, position: Position = Position.long):
    return SimpleNamespace(market_type=market_type, position=position)


@pytest.mark.parametrize(
    ("exchange_id", "market_type", "position", "expected"),
    [
        (ExchangeId.KUCOIN, MarketType.FUTURES, Position.long, KucoinPositionDeal),
        (ExchangeId.KUCOIN, MarketType.FUTURES, Position.short, KucoinPositionDeal),
        (ExchangeId.KUCOIN, MarketType.MARGIN, Position.short, KucoinShortDeal),
        # Autotrade settings store the enum value, not the member.
        ("kucoin", MarketType.FUTURES, Position.long, KucoinPositionDeal),
    ],
)
def test_kucoin_bots_use_kucoin_deals(exchange_id, market_type, position, expected):
    assert deal_class(exchange_id, bot(market_type, position)) is expected


def test_kucoin_spot_long_is_not_implemented():
    with pytest.raises(NotImplementedError, match="Spot trading"):
        deal_class(ExchangeId.KUCOIN, bot(MarketType.SPOT, Position.long))


@pytest.mark.parametrize("market_type", list(MarketType))
@pytest.mark.parametrize("position", list(Position))
def test_okx_never_runs_another_exchanges_deals(market_type, position):
    with pytest.raises(NotImplementedError, match="OKX deals"):
        deal_class(ExchangeId.OKX, bot(market_type, position))


@pytest.mark.parametrize("market_type", list(MarketType))
@pytest.mark.parametrize("position", list(Position))
def test_binance_deals_are_not_supported(market_type, position):
    with pytest.raises(NotImplementedError, match="Binance deals"):
        deal_class(ExchangeId.BINANCE, bot(market_type, position))


@pytest.mark.parametrize("position", list(Position))
def test_hyperliquid_futures_run_the_exchange_neutral_futures_deal(position):
    assert (
        deal_class(ExchangeId.HYPERLIQUID, bot(MarketType.FUTURES, position))
        is KucoinPositionDeal
    )


@pytest.mark.parametrize("market_type", [MarketType.SPOT, MarketType.MARGIN])
@pytest.mark.parametrize("position", list(Position))
def test_hyperliquid_has_no_spot_or_margin_deals(market_type, position):
    with pytest.raises(NotImplementedError, match="futures only"):
        deal_class(ExchangeId.HYPERLIQUID, bot(market_type, position))
