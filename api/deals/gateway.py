from threading import Lock
from typing import Type

from pybinbot import BinbotErrors, BotBase, BotModel, ExchangeId, MarketType, Status

from api.databases.crud.autotrade_crud import (
    OPEN_BOT_STATUSES,
    AutotradeCrud,
    PaperAutotradeCrud,
)
from api.databases.crud.paper_bot_crud import PaperBotCrud
from api.databases.tables.bot_table import BotTable, PaperBotTable
from api.deals.futures.futures_deal import FuturesPositionDeal
from api.deals.futures.simulated_deal import SimulatedPositionDeal
from api.exchange_apis.simulated.hyperliquid import SimulatedHyperliquidFutures

# The API runs one worker, so this makes checking the paper limits and opening
# the bot one step.
_paper_entry_lock = Lock()


def deal_class(
    exchange_id: ExchangeId | str, bot: BotBase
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

    # Where the settings that say how this gateway's bots trade are stored.
    settings_crud: type[AutotradeCrud] | type[PaperAutotradeCrud] = AutotradeCrud

    def __init__(self, bot: BotModel) -> None:
        self.autotrade_settings = self.settings_crud().get_settings()
        self.bot = bot
        self.deal = self.build_deal(bot)

    def build_deal(self, bot: BotModel) -> FuturesPositionDeal:
        return deal_class(self.autotrade_settings.exchange_id, bot)(bot)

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


class PaperDealGateway(DealGateway):
    """
    The same operations for a paper bot: its deal runs on the simulated
    exchange, and the paper settings and tables apply.
    """

    settings_crud = PaperAutotradeCrud

    def build_deal(self, bot: BotModel) -> SimulatedPositionDeal:
        # Raises for any market but Hyperliquid futures.
        deal_class(self.autotrade_settings.exchange_id, bot)
        return SimulatedPositionDeal(bot, futures_api=SimulatedHyperliquidFutures())

    def open_deal(self) -> BotModel:
        with _paper_entry_lock:
            if self.bot.status not in OPEN_BOT_STATUSES:
                self.check_open_limits()
            return self.deal.open_deal()

    def check_open_limits(self) -> None:
        """Refuse a new paper trade over the limits. The paper balance is
        unlimited, so these are the only limits."""
        open_pairs = PaperBotCrud().get_active_pairs()
        # Streaming and the simulated netted position assume one bot per pair.
        if self.bot.pair in open_pairs:
            raise BinbotErrors(f"A paper bot is already open for {self.bot.pair}")
        max_bots = self.autotrade_settings.max_active_autotrade_bots
        if len(open_pairs) >= max_bots:
            raise BinbotErrors(
                f"The limit of {max_bots} open paper bots is reached "
                "(max_active_autotrade_bots)"
            )

    def deactivation(self, algorithmic_close: bool = False) -> BotModel:
        # The simulated position is netted per pair: closing for a bot that
        # does not own it would close another paper bot's position. A bot in
        # error can own it only while no other bot is open on the pair.
        owns_position = self.bot.status in OPEN_BOT_STATUSES or (
            self.bot.status == Status.error
            and self.bot.pair not in PaperBotCrud().get_active_pairs()
        )
        if not owns_position:
            raise BinbotErrors("This paper bot has no open trade to close")
        return super().deactivation(algorithmic_close=algorithmic_close)
