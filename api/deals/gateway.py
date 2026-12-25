from typing import Type, Union

from pybinbot import BotModel, BinbotErrors, EntryMode, ExchangeId, MarketType, Position

from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.tables.bot_table import BotTable
from api.exchange_apis.kucoin.deals.short_deal import KucoinShortDeal
from api.exchange_apis.kucoin.futures.futures_deal import KucoinPositionDeal

Deal = Union[KucoinShortDeal, KucoinPositionDeal]


def deal_class(exchange_id: ExchangeId | str, bot: BotModel) -> Type[Deal]:
    """The deal class for the configured exchange and the bot's market.

    Each exchange is listed explicitly, so one exchange never runs another
    exchange's deals. A market an exchange does not support raises
    NotImplementedError before any order is sent.
    """
    exchange = ExchangeId(exchange_id)
    match exchange:
        case ExchangeId.KUCOIN:
            if bot.market_type == MarketType.FUTURES:
                return KucoinPositionDeal
            if bot.position == Position.short:
                return KucoinShortDeal
            raise NotImplementedError(
                "Spot trading is not supported for Kucoin exchange"
            )
        case ExchangeId.OKX:
            raise NotImplementedError("OKX deals are not implemented yet")
        case ExchangeId.HYPERLIQUID:
            # The futures deal runs on any FuturesExchange client.
            if bot.market_type == MarketType.FUTURES:
                return KucoinPositionDeal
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
        if (
            bot.entry_mode == EntryMode.conditional_limit
            and self.autotrade_settings.exchange_id != ExchangeId.KUCOIN
        ):
            raise BinbotErrors("Conditional entry currently requires KuCoin futures")
        self.bot = bot
        self.db_table = db_table
        self.deal: Deal = deal_class(self.autotrade_settings.exchange_id, bot)(
            bot, db_table=db_table
        )

    def open_deal(self) -> BotModel:
        """
        Abstract method for opening deals during creation
        """
        return self.deal.open_deal()

    def update_logs(self, message: str | list[str]) -> BotTable:
        """
        Abstract method for updating logs during bot runtime
        """
        return self.deal.controller.update_logs(bot=self.bot, log_message=message)

    def deactivation(self, algorithmic_close: bool = False) -> BotModel:
        """
        Abstract method for deactivation (which is pretty much closing all deals) during bot runtime
        """
        return self.deal.close_all(algorithmic_close=algorithmic_close)

    def deal_exit_orchestration(
        self, close_price: float, open_price: float
    ) -> BotModel:
        """
        Abstract method for streaming deals during bot runtime
        """
        if isinstance(self.deal, KucoinPositionDeal):
            raise NotImplementedError(
                "KuCoin futures lifecycle orchestration belongs to streaming."
            )
        return self.deal.deal_exit_orchestration(
            close_price=close_price, open_price=open_price
        )

    def save(self, bot: BotModel) -> BotTable:
        """
        Abstract method for saving bot state
        """
        return self.deal.controller.save(bot)
