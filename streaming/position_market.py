from time import time
from typing import Union

from pybinbot import (
    BotModel,
    Candles,
    FuturesPosition,
    HABollinguerSpread,
    Indicators,
    KucoinApi,
    FuturesExchange,
    KucoinKlineIntervals,
    Status,
    round_numbers,
)

from api.deals.futures.futures_deal import FuturesPositionDeal
from api.tools.utils import clamp
from streaming.base import BaseStreaming


class PositionMarket:
    """
    Analytics for position deal exist
    """

    def __init__(
        self,
        execution: FuturesPositionDeal,
        api: Union[KucoinApi, FuturesExchange],
        symbol: str,
        base_streaming: BaseStreaming,
        market_symbol: str,
    ) -> None:
        self.execution = execution
        self.api = api
        self.symbol = symbol
        # The name the exchange gives the market (BTC on Hyperliquid).
        self.market_symbol = market_symbol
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
        interval: KucoinKlineIntervals | None = None,
    ) -> tuple[list, list]:
        """
        Converts raw klines to DataFrames for indicator calculations.
        Candles come from the sweep's shared market feed.
        """
        market_interval = interval or self.base_streaming.interval
        market_feed = self.base_streaming.market_feed
        self.klines = market_feed.klines(self.api, self.market_symbol, market_interval)
        self.btc_klines = market_feed.klines(
            self.base_streaming.benchmark_api,
            self.base_streaming.benchmark_symbol,
            market_interval,
        )

        raw_candles = Candles(
            exchange=self.base_streaming.exchange,
            candles=[row[:7] for row in self.klines],
        )
        self.df = raw_candles.pre_process()

        raw_btc_candles = Candles(
            exchange=self.base_streaming.exchange,
            candles=[row[:7] for row in self.btc_klines],
        )
        self.btc_df = raw_btc_candles.pre_process()

        self.df = Indicators.bollinguer_spreads(self.df)
        self.btc_df = Indicators.bollinguer_spreads(self.btc_df, window=20)

        self.df = raw_candles.post_process(self.df)
        self.btc_df = raw_btc_candles.post_process(self.btc_df)

        return self.klines, self.btc_klines

    def position_updates(self, position: FuturesPosition | None = None) -> BotModel:
        """
        Due to ADL, position size (number of contracts can change)
        Therefore we need to keep base_order_size up to date at all times, so that exit execution can succeed with correct qty
        """
        if self.execution.active_bot.deal.base_order_size > 0:
            old_size = self.execution.active_bot.deal.base_order_size
            old_commissions = self.execution.active_bot.deal.total_commissions
            if position is None:
                exchange_symbol = self.execution.exchange_symbol
                position = self.base_streaming.futures_api.get_position(exchange_symbol)
            # None is a confirmed flat position.
            if position is not None:
                new_size = round_numbers(position.quantity, self.qty_precision)
                self.execution.active_bot.deal.current_position_qty = new_size
                if new_size != old_size:
                    self.execution.active_bot.deal.base_order_size = new_size
                    self.execution.active_bot.add_log(
                        f"Position size updated from system. Old size: {old_size}, new size: {new_size}."
                    )

                if (
                    position.commission is not None
                    and old_commissions != position.commission
                ):
                    self.execution.active_bot.deal.total_commissions = (
                        position.commission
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
