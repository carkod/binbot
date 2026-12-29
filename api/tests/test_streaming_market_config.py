from typing import Any, cast
from unittest.mock import Mock

import pytest
from pybinbot import ExchangeId, HyperliquidFutures, KucoinKlineIntervals

from api.databases.tables.autotrade_table import AutotradeTable
from streaming.base import BaseStreaming
from cronjobs.cvd.contracts import load_contracts
from streaming.position_market import PositionMarket


@pytest.fixture
def configured_streaming(monkeypatch, fiat):
    settings = AutotradeTable(exchange_id=ExchangeId.KUCOIN, fiat=fiat)
    monkeypatch.setattr(
        "streaming.base.AutotradeCrud.get_settings", lambda self: settings
    )
    for name in (
        "Config",
        "TelegramDelivery",
        "KucoinApi",
        "futures_exchange",
        "SwingProtectionFeed",
        "SymbolsCrud",
    ):
        monkeypatch.setattr(f"streaming.base.{name}", Mock())
    bots = Mock()
    bots.get_active_pairs.return_value = [f"SOL{fiat}"]
    grids = Mock()
    grids.get_active_symbols.return_value = [f"ETH{fiat}", f"SOL{fiat}"]
    monkeypatch.setattr("streaming.base.BotTableCrud", Mock(return_value=bots))
    monkeypatch.setattr("streaming.base.GridLadderCrud", Mock(return_value=grids))

    return BaseStreaming()


@pytest.mark.parametrize(
    "fiat,benchmark_symbol",
    [
        ("USDT", "BTC-USDT"),
        ("USDC", "BTC-USDC"),
        ("EUR", "BTC-EUR"),
        ("BTC", "BTC-USDT"),
    ],
)
def test_streaming_uses_configured_fiat_and_processes_registered_positions(
    fiat, benchmark_symbol, configured_streaming
):
    streaming = configured_streaming
    assert streaming.benchmark_symbol == benchmark_symbol
    assert streaming.interval == KucoinKlineIntervals.FIFTEEN_MINUTES
    assert set(streaming.active_bot_pairs) == {f"SOL{fiat}", f"ETH{fiat}"}
    assert streaming.active_grid_ladder_pairs == [f"ETH{fiat}", f"SOL{fiat}"]
    # KuCoin has no all-mids read, so its candles are read every sweep.
    assert streaming.market_feed.hyperliquid is None


@pytest.mark.parametrize("entrypoint", [BaseStreaming, load_contracts])
def test_streaming_rejects_binance_configuration_before_loading_exchange_data(
    monkeypatch, entrypoint
):
    settings = AutotradeTable(exchange_id=ExchangeId.BINANCE)
    monkeypatch.setattr(
        "streaming.base.AutotradeCrud.get_settings", lambda self: settings
    )

    with pytest.raises(NotImplementedError, match="(?i)binance"):
        entrypoint()


def test_cvd_collection_is_not_implemented_for_okx(monkeypatch):
    settings = AutotradeTable(exchange_id=ExchangeId.OKX)
    monkeypatch.setattr(
        "streaming.base.AutotradeCrud.get_settings", lambda self: settings
    )

    with pytest.raises(NotImplementedError, match="CVD .* okx"):
        load_contracts()


@pytest.mark.parametrize("fiat", ["USDC"])
def test_hyperliquid_streaming_trades_and_benchmarks_on_hyperliquid(monkeypatch, fiat):
    settings = AutotradeTable(exchange_id=ExchangeId.HYPERLIQUID, fiat=fiat)
    monkeypatch.setattr(
        "streaming.base.AutotradeCrud.get_settings", lambda self: settings
    )
    hyperliquid = Mock(spec=HyperliquidFutures)
    factory = Mock(return_value=hyperliquid)
    for name in ("Config", "TelegramDelivery", "KucoinApi", "SymbolsCrud"):
        monkeypatch.setattr(f"streaming.base.{name}", Mock())
    monkeypatch.setattr("streaming.base.futures_exchange", factory)
    monkeypatch.setattr("streaming.base.SwingProtectionFeed", Mock())
    bots = Mock()
    bots.get_active_pairs.return_value = []
    monkeypatch.setattr("streaming.base.BotTableCrud", Mock(return_value=bots))
    grids = Mock()
    grids.get_active_symbols.return_value = []
    monkeypatch.setattr("streaming.base.GridLadderCrud", Mock(return_value=grids))

    streaming = BaseStreaming()

    assert factory.call_args.args[0] == ExchangeId.HYPERLIQUID
    assert streaming.futures_api is hyperliquid
    # BTC candles come from Hyperliquid's own BTC contract.
    assert streaming.benchmark_api is hyperliquid
    assert streaming.benchmark_symbol == "BTC"
    # Hyperliquid mids keep the shared candles current between reads.
    assert streaming.market_feed.hyperliquid is hyperliquid


@pytest.mark.parametrize(
    "fiat,benchmark_symbol",
    [
        ("USDT", "BTC-USDT"),
        ("USDC", "BTC-USDC"),
        ("EUR", "BTC-EUR"),
        ("BTC", "BTC-USDT"),
    ],
)
def test_position_analytics_reads_kucoin_benchmark_in_configured_fiat(
    fiat, benchmark_symbol, configured_streaming
):
    market = cast(Any, PositionMarket.__new__(PositionMarket))
    market.symbol = f"SOL{fiat}"
    market.market_symbol = f"SOL{fiat}M"
    start = 1_790_000_000_000
    rows = [
        [start + i * 900_000, 100, 102, 99, 101, 10, start + (i + 1) * 900_000]
        for i in range(200)
    ]
    market.api = Mock()
    market.api.get_ui_klines.return_value = rows
    benchmark = Mock()
    # KuCoin spot adapters include quote turnover after the OHLCV fields.
    benchmark.get_ui_klines.return_value = [row + [1010] for row in rows]
    configured_streaming.kucoin_api = benchmark
    configured_streaming.benchmark_api = benchmark
    market.base_streaming = configured_streaming

    market.dataframe_ops(interval=KucoinKlineIntervals.FIVE_MINUTES)

    # Candles are read under the exchange's own name for the contract.
    market.api.get_ui_klines.assert_called_once_with(
        symbol=f"SOL{fiat}M", interval="5min"
    )
    benchmark.get_ui_klines.assert_called_once_with(
        symbol=benchmark_symbol, interval="5min"
    )
    assert market.df["close"].iloc[-1] == 101
    assert market.btc_df["close"].iloc[-1] == 101
    assert market.btc_df["open_time"].iloc[-1] == rows[-1][0]
