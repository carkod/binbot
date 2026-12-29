from pybinbot import (
    BotModel,
    ExchangeId,
    FuturesExchange,
    HyperliquidFutures,
    KucoinApi,
    KucoinKlineIntervals,
    MarketType,
    Position,
    round_numbers,
)
from pybinbot.shared.telegram_delivery import TelegramDelivery

from api.databases.crud.autotrade_crud import AutotradeCrud, PaperAutotradeCrud
from api.databases.crud.bot_crud import BotTableCrud
from api.databases.crud.paper_bot_crud import PaperBotCrud
from api.databases.crud.grid_ladder_crud import GridLadderCrud
from api.databases.crud.symbols_crud import SymbolsCrud
from api.databases.tables.autotrade_table import AutotradeTable, PaperAutotradeTable
from api.databases.utils import get_db_session
from api.deals.futures.futures_deal import FuturesPositionDeal
from api.exchange_apis.futures_exchange import futures_exchange
from api.tools.config import Config
from streaming.kucoin_rate_limiter import KucoinRateLimiter
from streaming.market_feed import MarketFeed
from streaming.swing_protection import SwingProtectionFeed


# Exchanges whose futures bots streaming can run.
STREAMING_EXCHANGES = frozenset({ExchangeId.KUCOIN, ExchangeId.HYPERLIQUID})


class BaseStreaming:
    """
    Static data that doesn't change often, loaded once on startup and used across the application
    """

    # How a position sweep runs this set of bots; PaperStreaming overrides them.
    deal_class: type[FuturesPositionDeal] = FuturesPositionDeal
    alert_prefix = ""
    bot_page = "bots/futures/edit"

    def alerts_enabled(self) -> bool:
        """Failures of live bots are always sent."""
        return True

    def __init__(self) -> None:
        self.autotrade_crud: AutotradeCrud | PaperAutotradeCrud = AutotradeCrud()
        self.autotrade_settings: AutotradeTable | PaperAutotradeTable = (
            self.autotrade_crud.get_settings()
        )
        self.exchange = ExchangeId(self.autotrade_settings.exchange_id)
        if self.exchange not in STREAMING_EXCHANGES:
            raise NotImplementedError(
                f"Streaming is not implemented for {self.exchange.value}"
            )
        self.config = Config()
        self.telegram_delivery = TelegramDelivery()
        self.kucoin_api = KucoinApi(
            key=self.config.kucoin_key,
            secret=self.config.kucoin_secret,
            passphrase=self.config.kucoin_passphrase,
        )
        self.futures_api: FuturesExchange = futures_exchange(self.exchange, self.config)
        self.kucoin_rate_limiter = KucoinRateLimiter()
        self.swing_protection_feed = SwingProtectionFeed(self.futures_api)
        for api in (self.kucoin_api, self.futures_api):
            transport_option = getattr(api, "http_transport_option", None)
            if transport_option is not None:
                transport_option.interceptors.append(self.kucoin_rate_limiter)
        self.bot_controller: BotTableCrud | PaperBotCrud = BotTableCrud(
            runtime_only=True
        )
        self.symbols_crud = SymbolsCrud()
        with get_db_session() as session:
            self.active_grid_ladder_pairs = GridLadderCrud(session).get_active_symbols()
        # BTC candles that indicators compare each symbol against: KuCoin
        # reads its spot pair, other exchanges their own BTC contract.
        self.benchmark_api: KucoinApi | FuturesExchange
        if self.exchange == ExchangeId.KUCOIN:
            self.benchmark_api = self.kucoin_api
            self.benchmark_symbol = (
                "BTC-USDT"
                if self.autotrade_settings.fiat == "BTC"
                else f"BTC-{self.autotrade_settings.fiat}"
            )
        else:
            self.benchmark_api = self.futures_api
            self.benchmark_symbol = "BTC"
        self.market_feed = MarketFeed(
            hyperliquid=self.futures_api
            if isinstance(self.futures_api, HyperliquidFutures)
            else None
        )

        self.interval = KucoinKlineIntervals.FIFTEEN_MINUTES

        self.active_bot_pairs: list = self.get_all_active_pairs()

    def settings_changed(self) -> bool:
        """The exchange or fiat differs from the one these clients were built
        for, so they would manage new bots on the wrong exchange."""
        settings = self.autotrade_crud.get_settings()
        return (ExchangeId(settings.exchange_id), settings.fiat) != (
            self.exchange,
            self.autotrade_settings.fiat,
        )

    def get_all_active_pairs(self) -> list:
        """
        Reused by children classes
        so it needs to be reassigned to self.active_bot_pairs
        """
        bot_active_pairs = list(self.bot_controller.get_active_pairs())
        with get_db_session() as session:
            grid_ladder_active_pairs = GridLadderCrud(session).get_active_symbols()
        self.active_grid_ladder_pairs = grid_ladder_active_pairs
        active_pairs = list(set(bot_active_pairs + grid_ladder_active_pairs))
        self.active_bot_pairs = active_pairs
        return active_pairs

    def get_current_bot(self, symbol: str) -> BotModel | None:
        current_bot = self.bot_controller.get_active_for_symbol(symbol)
        if current_bot is None:
            return None
        return BotModel.dump_from_table(current_bot)

    def compute_single_bot_profit(self, bot: BotModel, current_price: float) -> float:
        if bot.deal and bot.deal.base_order_size > 0:
            price = (
                bot.deal.closing_price if bot.deal.closing_price > 0 else current_price
            )
            if bot.deal.opening_price > 0:
                buy_price = bot.deal.opening_price
                # Futures shorts profit when price falls, so the raw
                # (price - buy_price) return must be flipped; spot/margin
                # bots only ever go long here, so direction stays +1 for them.
                direction = (
                    -1
                    if bot.market_type == MarketType.FUTURES
                    and bot.position == Position.short
                    else 1
                )
                profit_change = ((price - buy_price) / buy_price) * 100 * direction
                if price == 0:
                    profit_change = 0
                return round_numbers(profit_change)
            else:
                return 0
        else:
            return 0
