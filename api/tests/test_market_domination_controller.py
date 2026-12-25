from unittest.mock import Mock
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlmodel import Session, col, delete, select

from api.charts.controllers import MarketDominationController
from api.databases.tables.autotrade_table import AutotradeTable
from api.databases.tables.futures_price_sample_table import FuturesPriceSampleTable
from api.databases.tables.market_breadth_table import MarketBreadthTable
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable
from api.databases.tables.top_gainers_losers_series_table import (
    TopGainersLosersSeriesTable,
)
from pybinbot import BinanceApi, ExchangeId, KucoinFutures
from tests import conftest


def _make_session() -> Session:
    assert conftest._test_engine is not None, (
        "create_test_tables fixture has not initialised the engine yet"
    )
    return Session(conftest._test_engine, expire_on_commit=False)


def _make_controller(
    exchange_id: ExchangeId, session: Session, fiat: str = "USDC"
) -> MarketDominationController:
    controller = MarketDominationController.__new__(MarketDominationController)
    controller.session = session
    controller.exchange = exchange_id
    controller.autotrade_settings = AutotradeTable(fiat=fiat, exchange_id=exchange_id)
    controller.autotrade_db = Mock()
    controller.autotrade_db.get_settings.return_value = controller.autotrade_settings
    return controller


@pytest.fixture(autouse=True)
def _clean_market_breadth():
    with _make_session() as session:
        session.execute(delete(MarketBreadthTable))
        session.execute(delete(FuturesPriceSampleTable))
        session.commit()
    yield
    with _make_session() as session:
        session.execute(delete(MarketBreadthTable))
        session.execute(delete(FuturesPriceSampleTable))
        session.commit()


def test_ingest_market_breadth_uses_binance_ticker_payload():
    session = _make_session()
    controller = _make_controller(ExchangeId.BINANCE, session)
    controller.binance_api = Mock(
        spec=BinanceApi,
        ticker_24=lambda: [
            {
                "symbol": "BTCUSDC",
                "lastPrice": "100",
                "priceChangePercent": "10",
                "volume": "5",
                "closeTime": 1710000000000,
            },
            {
                "symbol": "ETHUSDC",
                "lastPrice": "200",
                "priceChangePercent": "-5",
                "volume": "2",
                "closeTime": 1710000000000,
            },
            {
                "symbol": "XRPBTC",
                "lastPrice": "1",
                "priceChangePercent": "25",
                "volume": "99",
                "closeTime": 1710000000000,
            },
        ],
    )

    inserted = controller.ingest_market_breadth()

    assert inserted is not None
    assert inserted["advancers"] == 1
    assert inserted["decliners"] == 1
    assert inserted["total_volume"] == 7.0
    assert inserted["strength_index"] == pytest.approx(1 / 3)
    assert inserted["market_breadth"] == 0.0
    assert inserted["avg_gain"] == pytest.approx(10.0)
    assert inserted["avg_loss"] == pytest.approx(5.0)
    assert inserted["source"] == ExchangeId.BINANCE.value

    rows = session.exec(select(MarketBreadthTable)).all()
    assert len(rows) == 1
    assert rows[0].advancers == 1
    assert rows[0].decliners == 1
    assert rows[0].source == ExchangeId.BINANCE.value


@pytest.fixture
def registered_btc_contract():
    """Only registered KuCoin contracts get the 15m candle and open interest."""
    with _make_session() as session:
        session.add(SymbolTable(id="BTCUSDTM"))
        session.flush()
        session.add(
            SymbolExchangeTable(symbol_id="BTCUSDTM", exchange_id=ExchangeId.KUCOIN)
        )
        session.commit()
    yield
    with _make_session() as session:
        session.execute(
            delete(SymbolExchangeTable).where(
                col(SymbolExchangeTable.symbol_id) == "BTCUSDTM"
            )
        )
        session.execute(delete(SymbolTable).where(col(SymbolTable.id) == "BTCUSDTM"))
        session.commit()


def test_ingest_market_breadth_uses_kucoin_futures_contracts(
    monkeypatch, registered_btc_contract
):
    session = _make_session()
    scans = []

    def fake_activity(_api, symbols, boundary_ms):
        scans.append((symbols, boundary_ms))
        return {
            "BTCUSDTM": {
                "turnover_15m": 1200.0,
                "candle_price_change": 0.5,
                "open_interest": 3400.0,
            }
        }

    monkeypatch.setattr("api.charts.controllers.closed_candle_activity", fake_activity)
    controller = _make_controller(ExchangeId.KUCOIN, session, fiat="USDT")
    controller.kucoin_futures_api = Mock(
        spec=KucoinFutures,
        futures_market_api=SimpleNamespace(
            get_all_symbols=lambda: SimpleNamespace(
                data=[
                    SimpleNamespace(
                        symbol="BTCUSDTM",
                        status="Open",
                        settle_currency="USDT",
                        is_inverse=False,
                        last_trade_price="100",
                        price_chg_pct="0.1",
                        turnover_of24h="500",
                    ),
                    SimpleNamespace(
                        symbol="ETHUSDTM",
                        status="Open",
                        settle_currency="USDT",
                        is_inverse=False,
                        last_trade_price="200",
                        price_chg_pct="-0.05",
                        turnover_of24h="200",
                    ),
                    SimpleNamespace(
                        symbol="XBTUSDM",
                        status="Open",
                        settle_currency="USD",
                        is_inverse=False,
                        last_trade_price="1",
                        price_chg_pct="0.25",
                        turnover_of24h="999",
                    ),
                    SimpleNamespace(
                        symbol="CLOSEDUSDTM",
                        status="Closed",
                        settle_currency="USDT",
                        is_inverse=False,
                        last_trade_price="1",
                        price_chg_pct="0.25",
                        turnover_of24h="999",
                    ),
                ]
            )
        ),
    )

    inserted = controller.ingest_market_breadth()

    assert inserted is not None
    assert inserted["advancers"] == 1
    assert inserted["decliners"] == 1
    assert inserted["total_volume"] == 700.0
    assert inserted["strength_index"] == pytest.approx(1 / 3)
    assert inserted["market_breadth"] == 0.0
    price_samples = {
        sample.symbol: sample
        for sample in session.exec(select(FuturesPriceSampleTable)).all()
    }
    assert set(price_samples) == {"BTCUSDTM", "ETHUSDTM"}
    assert inserted["source"] == ExchangeId.KUCOIN.value

    [(symbols, boundary_ms)] = scans
    assert symbols == ["BTCUSDTM"]
    # The scan reads the candle that closed at the latest 15m boundary.
    assert boundary_ms % (15 * 60_000) == 0
    assert 0 <= inserted["timestamp"].timestamp() * 1000 - boundary_ms < 15 * 60_000
    btc = price_samples["BTCUSDTM"]
    assert (btc.turnover_15m, btc.candle_price_change, btc.open_interest) == (
        1200.0,
        0.5,
        3400.0,
    )
    eth = price_samples["ETHUSDTM"]
    assert (eth.turnover_15m, eth.candle_price_change, eth.open_interest) == (
        None,
        None,
        None,
    )


def test_ingest_market_breadth_skips_duplicate_timestamp_source():
    session = _make_session()
    controller = _make_controller(ExchangeId.BINANCE, session)

    def payload_factory():
        return [
            {
                "symbol": "BTCUSDC",
                "lastPrice": "100",
                "priceChangePercent": "10",
                "volume": "5",
                "closeTime": 1710000000000,
            }
        ]

    controller.binance_api = Mock(spec=BinanceApi, ticker_24=payload_factory)

    first = controller.ingest_market_breadth()
    second = controller.ingest_market_breadth()

    assert first is not None
    assert second is None  # unique constraint on (timestamp, source)
    rows = session.exec(select(MarketBreadthTable)).all()
    assert len(rows) == 1


def _seed_rows(session: Session, source: str, count: int):
    base = datetime(2026, 4, 1, 0, 0, 0, tzinfo=timezone.utc)
    for i in range(count):
        session.add(
            MarketBreadthTable(
                timestamp=base.replace(hour=i),
                source=source,
                advancers=10 + i,
                decliners=5 + i,
                adp=(10 + i - (5 + i)) / (10 + i + 5 + i),
                avg_gain=1.0,
                avg_loss=0.5,
                total_volume=100.0 * (i + 1),
                strength_index=0.4,
            )
        )
    session.commit()


def _ema(values: list[float], window: int) -> list[float]:
    alpha = 2 / (window + 1)
    smoothed: list[float] = []
    current: float | None = None

    for value in values:
        current = value if current is None else alpha * value + (1 - alpha) * current
        smoothed.append(current)

    return smoothed


def test_get_market_breadth_series_returns_parallel_arrays_newest_first():
    session = _make_session()
    _seed_rows(session, ExchangeId.BINANCE.value, count=5)

    controller = _make_controller(ExchangeId.BINANCE, session)
    result = controller.get_market_breadth_series(size=3, window=2)

    # fetch_size = size + window - 1 = 4
    assert result is not None
    assert len(result["timestamp"]) == 4
    # newest first
    assert result["timestamp"][0] > result["timestamp"][-1]
    # all stored fields are present
    for key in (
        "timestamp",
        "advancers",
        "decliners",
        "market_breadth",
        "market_breadth_ma",
        "avg_gain",
        "avg_loss",
        "total_volume",
        "strength_index",
    ):
        assert key in result
        assert len(result[key]) == 4
    chronological_market_breadth = [5 / (15 + 2 * i) for i in range(5)]
    expected_ema_newest_first = list(
        reversed(_ema(chronological_market_breadth, window=2))
    )[:4]
    assert result["market_breadth_ma"] == pytest.approx(expected_ema_newest_first)
    assert "cumulative_breadth" not in result


def test_get_market_breadth_series_filters_by_exchange():
    session = _make_session()
    _seed_rows(session, ExchangeId.BINANCE.value, count=3)
    _seed_rows(session, ExchangeId.KUCOIN.value, count=3)

    controller = _make_controller(ExchangeId.BINANCE, session)
    result = controller.get_market_breadth_series(
        size=10, window=1, exchange=ExchangeId.KUCOIN
    )

    # only kucoin rows should be returned
    assert result is not None
    assert len(result["timestamp"]) == 3
    assert result["market_breadth_ma"] == pytest.approx(result["market_breadth"])


def test_gainers_losers_aggregate_uses_registered_contracts_at_15_minute_snapshots(
    client,
):
    session = _make_session()
    symbols = [f"AGGTEST{i:02d}USDTM" for i in range(12)]
    other_exchange_symbol = "AGGBINANCEUSDTM"
    all_registered = [*symbols, other_exchange_symbol]
    session.add_all(SymbolTable(id=symbol) for symbol in all_registered)
    session.flush()
    session.add_all(
        SymbolExchangeTable(symbol_id=symbol, exchange_id=ExchangeId.KUCOIN)
        for symbol in symbols
    )
    session.add(
        SymbolExchangeTable(
            symbol_id=other_exchange_symbol, exchange_id=ExchangeId.BINANCE
        )
    )
    now = datetime(2026, 11, 10, 11, tzinfo=timezone.utc)
    previous = now - timedelta(minutes=15)
    session.add_all(
        MarketBreadthTable(
            timestamp=recorded_at,
            source=ExchangeId.KUCOIN.value,
            advancers=1,
            decliners=0,
            adp=1.0,
            avg_gain=1.0,
            avg_loss=0.0,
            total_volume=100.0,
            strength_index=1.0,
        )
        for recorded_at in (now, previous)
    )
    session.add_all(
        TopGainersLosersSeriesTable(
            source="kucoin_futures",
            recorded_at=recorded_at,
            side="gainer",
            rank=1,
            symbol=symbols[0],
            price_change_percent=5.0,
        )
        for recorded_at in (now, now.replace(hour=10))
    )
    session.add_all(
        FuturesPriceSampleTable(
            source="kucoin_futures",
            recorded_at=now,
            symbol=symbol,
            last_price=1.0,
            price_change_percent=5.0 if index < 8 else -2.0,
            turnover_24h=100.0,
        )
        for index, symbol in enumerate(symbols)
    )
    session.add_all(
        [
            FuturesPriceSampleTable(
                source="kucoin_futures",
                recorded_at=now,
                symbol="AGGUNREGISTEREDUSDTM",
                last_price=1.0,
                price_change_percent=300.0,
                turnover_24h=100.0,
            ),
            FuturesPriceSampleTable(
                source="kucoin_futures",
                recorded_at=now,
                symbol=other_exchange_symbol,
                last_price=1.0,
                price_change_percent=200.0,
                turnover_24h=100.0,
            ),
            FuturesPriceSampleTable(
                source="other",
                recorded_at=now,
                symbol=symbols[0],
                last_price=1.0,
                price_change_percent=400.0,
                turnover_24h=100.0,
            ),
            FuturesPriceSampleTable(
                source="kucoin_futures",
                recorded_at=previous,
                symbol=symbols[0],
                last_price=1.0,
                price_change_percent=1.0,
                turnover_24h=100.0,
            ),
            FuturesPriceSampleTable(
                source="kucoin_futures",
                recorded_at=now.replace(hour=10),
                symbol=symbols[0],
                last_price=1.0,
                price_change_percent=100.0,
                turnover_24h=100.0,
            ),
        ]
    )
    session.commit()

    try:
        response = client.get("/charts/gainers-losers-aggregate?limit=2")
        assert response.status_code == 200
        assert response.json()["data"] == [
            {
                "timestamp": "2026-11-10T11:00:00+00:00",
                "gainer_magnitude": 40.0,
                "loser_magnitude": 8.0,
                "advancers": 8,
                "decliners": 4,
            },
            {
                "timestamp": "2026-11-10T10:45:00+00:00",
                "gainer_magnitude": 1.0,
                "loser_magnitude": 0.0,
                "advancers": 1,
                "decliners": 0,
            },
        ]
    finally:
        session.execute(
            delete(TopGainersLosersSeriesTable).where(
                col(TopGainersLosersSeriesTable.symbol) == symbols[0]
            )
        )
        session.execute(
            delete(SymbolExchangeTable).where(
                col(SymbolExchangeTable.symbol_id).in_(all_registered)
            )
        )
        session.execute(
            delete(SymbolTable).where(col(SymbolTable.id).in_(all_registered))
        )
        session.commit()
        session.close()


def test_market_breadth_endpoint_preserves_strategy_series(client, monkeypatch):
    data = {
        "timestamp": ["2026-11-08 12:00:00+00:00"],
        "advancers": [2],
        "decliners": [0],
        "market_breadth": [1.0],
        "market_breadth_ma": [1.0],
        "avg_gain": [177.0],
        "avg_loss": [0.0],
        "total_volume": [2000.0],
        "strength_index": [1.0],
    }
    monkeypatch.setattr(
        "api.charts.routes.MarketDominationController",
        lambda session: SimpleNamespace(get_market_breadth_series=lambda size: data),
    )

    response = client.get("/charts/market-breadth?size=1")

    assert response.status_code == 200
    assert response.json()["data"] == data


def test_get_market_breadth_series_returns_none_when_empty():
    session = _make_session()
    controller = _make_controller(ExchangeId.BINANCE, session)
    assert controller.get_market_breadth_series() is None
