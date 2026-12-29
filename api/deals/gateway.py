from typing import Type

from pybinbot import BotModel, ExchangeId, MarketType

from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.tables.bot_table import BotTable, PaperBotTable
from api.deals.futures.futures_deal import FuturesPositionDeal


def deal_class(
    exchange_id: ExchangeId | str, bot: BotModel
) -> Type[FuturesPositionDeal]:
    """The deal class for the configured exchange and the bot's market.

    Each exchange is listed explicitly, so one exchange never runs another
    exchange's deals. A market an exchange does not support raises
    NotImplementedError before any order is sent.
    """
    exchange = ExchangeId(exchange_id)
    match exchange:
        case ExchangeId.KUCOIN:
            if bot.market_type == MarketType.FUTURES:
                return FuturesPositionDeal
            raise NotImplementedError("Kucoin supports futures only")
        case ExchangeId.OKX:
            raise NotImplementedError("OKX deals are not implemented yet")
        case ExchangeId.HYPERLIQUID:
            # The futures deal runs on any FuturesExchange client.
            if bot.market_type == MarketType.FUTURES:
                return FuturesPositionDeal
            raise NotImplementedError("Hyperliquid supports futures only")
        case ExchangeId.BINANCE:
            raise NotImplementedError("Binance deals are not supported")
        case _:
            raise NotImplementedError(
                f"Deals are not implemented for exchange {exchange.value}"
            )


class DealGateway:
    """
    The exchange-agnostic interface for deal operations. Bots use the same
    methods and parameters on every exchange; `deal_class` maps the exchange
    and market to the class that does the work.

    Methods here should be minimal to expose only the necessary common interface for deal operations.
    """

    def __init__(
        self,
        bot: BotModel,
        db_table: Type[BotTable],
    ) -> None:
        self.autotrade_settings = AutotradeCrud().get_settings()
        self.bot = bot
        self.db_table = db_table
        self.deal = deal_class(self.autotrade_settings.exchange_id, bot)(
            bot, db_table=db_table
        )

    def open_deal(self) -> BotModel:
        """
        Abstract method for opening deals during creation
        """
        return self.deal.open_deal()

    def update_logs(self, message: str | list[str]) -> BotTable | PaperBotTable:
        """
        Abstract method for updating logs during bot runtime
        """
        return self.deal.controller.update_logs(bot=self.bot, log_message=message)

    def deactivation(self, algorithmic_close: bool = False) -> BotModel:
        """
        Abstract method for deactivation (which is pretty much closing all deals) during bot runtime
        """
        return self.deal.close_all(algorithmic_close=algorithmic_close)

    def save(self, bot: BotModel) -> BotTable | PaperBotTable:
        """
        Abstract method for saving bot state
        """
        return self.deal.controller.save(bot)
