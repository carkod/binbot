from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest
from pybinbot import ExchangeId, KucoinKlineIntervals

from api.databases.tables.autotrade_table import AutotradeTable
from streaming.base import BaseStreaming
from streaming.cvd.contracts import load_contracts
from streaming.position_market import PositionMarket


@pytest.mark.parametrize("fiat", ["USDT", "USDC", "EUR"])
def test_streaming_uses_configured_fiat_and_processes_registered_positions(
    monkeypatch, fiat
):
    settings = AutotradeTable(exchange_id=ExchangeId.KUCOIN, fiat=fiat)
    monkeypatch.setattr(
        "streaming.base.AutotradeCrud.get_settings", lambda self: settings
    )
    for name in (
        "Config",
        "TelegramDelivery",
        "KucoinApi",
        "KucoinFutures",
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

    streaming = BaseStreaming()

    assert streaming.benchmark_symbol == f"BTC-{fiat}"
    assert streaming.interval == KucoinKlineIntervals.FIFTEEN_MINUTES
    assert set(streaming.active_bot_pairs) == {f"SOL{fiat}", f"ETH{fiat}"}
    assert streaming.active_grid_ladder_pairs == [f"ETH{fiat}", f"SOL{fiat}"]


@pytest.mark.parametrize("entrypoint", [BaseStreaming, load_contracts])
def test_streaming_rejects_binance_configuration_before_loading_exchange_data(
    monkeypatch, entrypoint
):
    settings = AutotradeTable(exchange_id=ExchangeId.BINANCE)
    monkeypatch.setattr(
        "streaming.base.AutotradeCrud.get_settings", lambda self: settings
    )

    with pytest.raises(NotImplementedError, match="Binance streaming"):
        entrypoint()


@pytest.mark.parametrize("fiat", ["USDT", "USDC", "EUR"])
def test_position_analytics_reads_kucoin_benchmark_in_configured_fiat(
    monkeypatch, fiat
):
    market = cast(Any, PositionMarket.__new__(PositionMarket))
    market.symbol = f"SOL{fiat}"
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
    market.base_streaming = SimpleNamespace(
        interval=KucoinKlineIntervals.FIFTEEN_MINUTES,
        exchange=ExchangeId.KUCOIN,
        benchmark_symbol=f"BTC-{fiat}",
        kucoin_api=benchmark,
    )

    market.dataframe_ops(interval=KucoinKlineIntervals.FIVE_MINUTES)

    market.api.get_ui_klines.assert_called_once_with(
        symbol=f"SOL{fiat}", interval="5min"
    )
    benchmark.get_ui_klines.assert_called_once_with(
        symbol=f"BTC-{fiat}", interval="5min"
    )
    assert market.df["close"].iloc[-1] == 101
    assert market.btc_df["close"].iloc[-1] == 101
    assert market.btc_df["open_time"].iloc[-1] == rows[-1][0]
