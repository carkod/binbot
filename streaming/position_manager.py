from pandas import DataFrame
from pybinbot import (
    BotModel,
    ExchangeId,
    MarketType,
)

from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.tables.bot_table import BotTable
from api.deals.gateway import DealGateway
from api.exchange_apis.kucoin.futures.futures_deal import KucoinPositionDeal
from streaming.apex_flow_closing import ApexFlowClose
from streaming.base import BaseStreaming
from streaming.lifecycle import Lifecycle


class PositionManager:
    def __init__(self, base: BaseStreaming, symbol: str) -> None:
        if base.exchange != ExchangeId.KUCOIN:
            raise NotImplementedError(
                "Binance streaming is not supported; configure KuCoin"
            )
        super().__init__()
        # Gets any signal to restart streaming
        self.autotrade_controller = AutotradeCrud()
        self.symbol_data = base.symbols_crud.get_symbol(symbol)
        self.autotrade_settings = self.autotrade_controller.get_settings()
        self.price_precision = self.symbol_data.price_precision
        self.qty_precision = self.symbol_data.qty_precision
        self.base_streaming = base
        self.symbol = symbol

        self.current_bot: BotModel | None = None
        self.klines: list[list[float]] = []
        self.btc_klines: list[list[float]] = []
        self.df = DataFrame()
        self.btc_df = DataFrame()
        self.apex_flow_closing: ApexFlowClose | None = None

    def load_current_bots(self) -> None:
        current_bot_payload = self.base_streaming.get_current_bot(self.symbol)
        if current_bot_payload:
            self.current_bot = BotModel.model_validate(current_bot_payload)

    def process_deal(self) -> None:
        """
        Updates deals with klines websockets,
        when price and symbol match existent deal
        """
        if self.symbol not in self.base_streaming.active_bot_pairs:
            return

        self.current_bot = self.base_streaming.get_current_bot(self.symbol)
        bot = self.current_bot
        db_table = BotTable

        if bot is None:
            return

        if self.base_streaming.exchange != ExchangeId.KUCOIN:
            raise NotImplementedError("Order updates only implemented for Kucoin")

        if bot.market_type == MarketType.FUTURES:
            controller = self.base_streaming.bot_controller
            execution = KucoinPositionDeal(
                bot=bot,
                db_table=db_table,
                kucoin_futures_api=self.base_streaming.kucoin_futures_api,
                controller=controller,
                symbols_crud=self.base_streaming.symbols_crud,
                interval_ms=self.base_streaming.interval.get_ms(),
            )
            Lifecycle(
                execution=execution,
                base_streaming=self.base_streaming,
            ).process_tick()
            return

        DealGateway(
            bot=bot,
            db_table=db_table,
        ).deal_exit_orchestration(0, 0)
