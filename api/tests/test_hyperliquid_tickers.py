from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest
from pybinbot import ExchangeId
from sqlmodel import Session, select

from api.charts.controllers import MarketDominationController
from api.databases.crud.top_gainers_losers_series_crud import TopGainersLosersSeriesCrud
from api.databases.tables.autotrade_table import AutotradeTable
from api.databases.tables.futures_price_sample_table import FuturesPriceSampleTable
from api.databases.tables.market_breadth_table import MarketBreadthTable
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable
from api.databases.tables.top_gainers_losers_series_table import (
    TopGainersLosersSeriesTable,
)
from sqlmodel import SQLModel, create_engine

TICKERS = "api.exchange_apis.hyperliquid.tickers.HyperliquidFuturesPublic"


def context(price: float, reference: float = 100) -> dict[str, str]:
    return {"markPx": str(price), "prevDayPx": str(reference), "dayNtlVlm": "5000"}


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        session.add(
            AutotradeTable(
                id="autotrade_settings",
                exchange_id=ExchangeId.HYPERLIQUID,
                fiat="USDC",
            )
        )
        for symbol_id, name, active in (
            ("XBTUSDCM", "BTC", True),
            ("1000PEPEUSDCM", "kPEPE", True),
            ("XYZTSLAUSDCM", "xyz:TSLA", False),
        ):
            session.add(
                SymbolTable(
                    id=symbol_id, base_asset=name, quote_asset="USDC", active=active
                )
            )
            session.add(
                SymbolExchangeTable(
                    symbol_id=symbol_id,
                    exchange_id=ExchangeId.HYPERLIQUID,
                    instrument_id=name,
                )
            )
        session.commit()
        yield session


@pytest.fixture
def prices():
    markets = {
        "": {"BTC": context(110), "kPEPE": context(95), "UNLISTED": context(300)},
        "xyz": {"xyz:TSLA": context(200)},
    }
    with patch(TICKERS) as client:
        client.return_value.get_asset_contexts.side_effect = lambda dex: markets[dex]
        yield markets


def test_breadth_on_hyperliquid_uses_its_own_active_markets(session, prices):
    controller = MarketDominationController(session=session)
    controller.binance_api = Mock()
    controller.ingest_market_breadth()

    breadth = session.exec(select(MarketBreadthTable)).one()
    assert (breadth.source, breadth.advancers, breadth.decliners) == (
        "hyperliquid",
        1,
        1,
    )
    samples = session.exec(select(FuturesPriceSampleTable)).all()
    assert {(row.source, row.symbol) for row in samples} == {
        ("hyperliquid_futures", "XBTUSDCM"),
        ("hyperliquid_futures", "1000PEPEUSDCM"),
    }
    controller.binance_api.ticker_24.assert_not_called()
    [aggregate] = TopGainersLosersSeriesCrud.query_aggregate_series(session)
    assert (aggregate["advancers"], aggregate["decliners"]) == (1, 1)


def test_movers_on_hyperliquid_never_mix_with_kucoin_samples(session, prices):
    crud = TopGainersLosersSeriesCrud(session=session)
    session.add(
        FuturesPriceSampleTable(
            source="kucoin_futures",
            recorded_at=datetime.now(timezone.utc) + timedelta(minutes=1),
            symbol="XBTUSDTM",
            last_price=1,
            price_change_percent=50,
            turnover_24h=1,
        )
    )
    session.add(
        FuturesPriceSampleTable(
            source="hyperliquid_futures",
            recorded_at=datetime.now(timezone.utc) - timedelta(hours=1),
            symbol="XBTUSDCM",
            last_price=100,
            price_change_percent=0,
            turnover_24h=1,
        )
    )
    crud.ingest(top=1)

    rows = session.exec(select(TopGainersLosersSeriesTable)).all()
    assert {(row.side, row.symbol) for row in rows} == {
        ("gainer", "XBTUSDCM"),
        ("loser", "1000PEPEUSDCM"),
    }
    movers = crud.query_fastest_movers()
    assert movers["source"] == "hyperliquid_futures"
    assert [row["symbol"] for row in movers["gainers"]] == ["XBTUSDCM"]
    assert movers["gainers"][0]["price_change_1h_percent"] == pytest.approx(10)
    assert crud.query_series()[0]["source"] == "hyperliquid_futures"
