from time import time
from typing import Union

from kucoin_universal_sdk.generate.futures.positions.model_get_position_details_resp import (
    GetPositionDetailsResp,
)
from pybinbot import (
    BinanceApi,
    BinanceKlineIntervals,
    BotModel,
    Candles,
    ExchangeId,
    HABollinguerSpread,
    Indicators,
    KucoinApi,
    KucoinFutures,
    KucoinKlineIntervals,
    Status,
    convert_to_kucoin_symbol,
    round_numbers,
)

from api.exchange_apis.kucoin.futures.futures_deal import KucoinPositionDeal
from api.tools.utils import clamp
from streaming.base import BaseStreaming


class PositionMarket:
    """
    Analytics for position deal exist
    """

    def __init__(
        self,
        execution: KucoinPositionDeal,
        api: Union[BinanceApi, KucoinApi, KucoinFutures],
        symbol: str,
        base_streaming: BaseStreaming,
    ) -> None:
        self.execution = execution
        self.api = api
        self.symbol = symbol
        self.base_streaming = base_streaming
        self.symbol_data = base_streaming.symbols_crud.get_symbol(symbol)
        self.qty_precision = self.symbol_data.qty_precision
        self.klines: list = []
        self.btc_klines: list = []

    def build_bb_spreads(self) -> HABollinguerSpread:
        """
        Builds the bollinguer bands spreads without using pandas_ta
        """
        data = self.klines
        if len(data) < 200:
            return HABollinguerSpread(bb_high=0, bb_mid=0, bb_low=0)

        bb_spreads = HABollinguerSpread(
            bb_high=self.df["bb_upper"].iloc[-1],
            bb_mid=self.df["bb_mid"].iloc[-1],
            bb_low=self.df["bb_lower"].iloc[-1],
        )

        return bb_spreads

    def build_bb_metrics(self) -> tuple[float, float] | None:
        bb_spreads = self.build_bb_spreads()
        if bb_spreads.bb_high == 0 or bb_spreads.bb_low == 0:
            return None

        top_spread = (
            abs((bb_spreads.bb_high - bb_spreads.bb_mid) / bb_spreads.bb_high) * 100
        )
        bottom_spread = (
            abs((bb_spreads.bb_mid - bb_spreads.bb_low) / bb_spreads.bb_mid) * 100
        )

        return (
            clamp(top_spread, 1.5, 6.0),
            clamp(bottom_spread, 1.0, 4.0),
        )

    def dataframe_ops(
        self,
        interval: BinanceKlineIntervals | KucoinKlineIntervals | None = None,
        benchmark_interval: BinanceKlineIntervals | None = None,
    ) -> tuple[list, list]:
        """
        Converts raw klines to DataFrames for indicator calculations.
        """
        market_interval = interval or self.base_streaming.interval
        btc_interval = benchmark_interval or self.base_streaming.binance_interval
        # Get klines from the appropriate exchange
        self.klines = self.api.get_ui_klines(
            symbol=self.symbol,
            interval=str(market_interval.value),
        )
        self.btc_klines = self.base_streaming.binance_api.get_ui_klines(
            symbol="BTCUSDT",
            interval=btc_interval.value,
        )

        raw_candles = Candles(
            exchange=self.base_streaming.exchange,
            candles=self.klines.copy(),
        )
        self.df = raw_candles.pre_process()

        raw_btc_candles = Candles(
            exchange=ExchangeId.BINANCE,
            candles=self.btc_klines.copy(),
        )
        self.btc_df = raw_btc_candles.pre_process()

        self.df = Indicators.bollinguer_spreads(self.df)
        self.btc_df = Indicators.bollinguer_spreads(self.btc_df, window=20)

        self.df = raw_candles.post_process(self.df)
        self.btc_df = raw_btc_candles.post_process(self.btc_df)

        return self.klines, self.btc_klines

    def position_updates(
        self, position: GetPositionDetailsResp | None = None
    ) -> BotModel:
        """
        Due to ADL, position size (number of contracts can change)
        Therefore we need to keep base_order_size up to date at all times, so that exit execution can succeed with correct qty
        """
        if self.execution.active_bot.deal.base_order_size > 0:
            old_size = self.execution.active_bot.deal.base_order_size
            old_commissions = self.execution.active_bot.deal.total_commissions
            if position is None:
                kucoin_symbol = convert_to_kucoin_symbol(self.execution.active_bot)
                position = self.base_streaming.kucoin_futures_api.get_futures_position(
                    kucoin_symbol
                )
            # position.current_qty can be positive or negative depending on the strategy
            if position and abs(int(position.current_qty)) > 0:
                new_size = round_numbers(
                    abs(int(position.current_qty)), self.qty_precision
                )
                self.execution.active_bot.deal.current_position_qty = new_size
                if new_size != old_size:
                    self.execution.active_bot.deal.base_order_size = new_size
                    self.execution.active_bot.add_log(
                        f"Position size updated from system. Old size: {old_size}, new size: {new_size}."
                    )

                if old_commissions != float(position.current_comm):
                    self.execution.active_bot.deal.total_commissions = float(
                        position.current_comm
                    )
                self.execution.controller.save(data=self.execution.active_bot)
            else:
                # Only backfill for active bots — pending/inactive/completed bots
                # have no live position to reconcile and must never be marked error
                # here (e.g. an expired→inactive bot still has base_order_size > 0).
                if self.execution.active_bot.status != Status.active:
                    return self.execution.active_bot
                # Grace window: the position endpoint lags the order fill by up to
                # one candle interval. Skipping backfill during this window prevents
                # a false error on the same tick the entry fills.
                now_ms = int(time() * 1000)
                grace_ms = self.base_streaming.interval.get_ms()
                if (
                    self.execution.active_bot.deal.opening_timestamp > 0
                    and (now_ms - self.execution.active_bot.deal.opening_timestamp)
                    < grace_ms
                ):
                    self.execution.active_bot.add_log(
                        "Position not yet propagated to exchange endpoint; "
                        "within entry grace window. Skipping backfill."
                    )
                    self.execution.controller.save(data=self.execution.active_bot)
                    return self.execution.active_bot
                self.execution.active_bot = (
                    self.execution.backfill_position_from_fills()
                )
                self.execution.controller.save(data=self.execution.active_bot)

        return self.execution.active_bot
