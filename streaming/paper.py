"""Run paper bots in the position sweep.

A paper bot runs the same lifecycle as a live bot. Only what it trades on and
where it is stored differ: the simulated exchange and the paper tables. The
market data feed is the live one, so paper bots add no price requests of
their own for symbols that live bots already read.
"""

from pybinbot import ExchangeId, HyperliquidFutures

from api.databases.crud.autotrade_crud import PaperAutotradeCrud
from api.databases.crud.paper_bot_crud import PaperBotCrud
from api.deals.futures.simulated_deal import SimulatedPositionDeal
from api.exchange_apis.simulated.hyperliquid import SimulatedHyperliquidFutures
from streaming.base import BaseStreaming


class PaperStreaming(BaseStreaming):
    deal_class = SimulatedPositionDeal
    alert_prefix = "[PAPER] "
    bot_page = "paper-trading"

    def __init__(self, live: BaseStreaming) -> None:
        if not isinstance(live.futures_api, HyperliquidFutures):
            raise NotImplementedError(
                "Paper trading needs Hyperliquid as the live exchange, not "
                f"{ExchangeId(live.exchange).value}"
            )
        # Everything not set below is shared with the live sweep.
        self.__dict__.update(live.__dict__)
        self.autotrade_crud = PaperAutotradeCrud()
        self.autotrade_settings = self.autotrade_crud.get_settings()
        self.simulator = SimulatedHyperliquidFutures(
            live_quote=self.current_quote,
            rate_limiter=live.futures_api.rate_limiter,
        )
        self.futures_api = self.simulator
        self.bot_controller = PaperBotCrud(runtime_only=True)
        self.active_grid_ladder_pairs = []
        self.active_bot_pairs = self.get_all_active_pairs()

    def alerts_enabled(self) -> bool:
        """Read now, so that the switch applies without a restart."""
        return self.autotrade_crud.get_settings().telegram_signals

    def current_quote(self, symbol: str) -> tuple[float, int]:
        """The sweep's mid and when it was read, else the exchange ticker."""
        if symbol in self.market_feed.mids:
            return self.market_feed.mids[symbol], self.market_feed.mids_read_ms
        return self.simulator.ticker_quote(symbol)

    def get_all_active_pairs(self) -> list:
        self.active_bot_pairs = list(self.bot_controller.get_active_pairs())
        return self.active_bot_pairs
