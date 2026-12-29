import logging

from pybinbot import BotModel, DealType, ExchangeId, OrderStatus

from api.databases.crud.autotrade_crud import PaperAutotradeCrud
from api.databases.crud.paper_bot_crud import PaperBotCrud
from api.databases.crud.symbols_crud import SymbolsCrud
from api.deals.futures.futures_deal import FuturesPositionDeal
from api.exchange_apis.simulated.hyperliquid import SimulatedHyperliquidFutures


class SimulatedPositionDeal(FuturesPositionDeal):
    """
    The futures deal of a paper bot: the same deal logic on the simulated
    exchange, saved in the paper tables and sized by the paper settings.
    """

    crud_class = PaperBotCrud
    settings_crud = PaperAutotradeCrud
    futures_api: SimulatedHyperliquidFutures
    controller: PaperBotCrud
    # Paper fills are booked as the order is placed; there is nothing to wait for.
    CLOSE_ALL_FILL_CHECK_SLEEP_S = 0.0

    def __init__(
        self,
        bot: BotModel,
        futures_api: SimulatedHyperliquidFutures,
        controller: PaperBotCrud | None = None,
        symbols_crud: SymbolsCrud | None = None,
        interval_ms: int | None = None,
    ) -> None:
        super().__init__(
            bot=bot,
            futures_api=futures_api,
            controller=controller or PaperBotCrud(),
            # Not the live exchange's symbol names.
            symbols_crud=symbols_crud or SymbolsCrud(ExchangeId.HYPERLIQUID),
            interval_ms=interval_ms,
        )
        self.fiat = self.settings_crud().get_settings().fiat

    def log_balance(self, moment: str) -> None:
        """The paper balance is unlimited, so there is nothing to compare."""

    def close_all(
        self,
        algorithmic_close: bool = False,
        *,
        deal_type: DealType = DealType.panic_close,
        market_only: bool = False,
    ) -> BotModel:
        self.record_unreconciled_entry()
        return super().close_all(
            algorithmic_close, deal_type=deal_type, market_only=market_only
        )

    def record_unreconciled_entry(self) -> None:
        """Record an entry fill that streaming has not seen yet. A close would
        otherwise leave the trade with no opening price, so with no P&L."""
        bot = self.active_bot
        entry = next(
            (o for o in bot.orders if o.deal_type == DealType.base_order), None
        )
        if entry is None or bot.deal.opening_price > 0:
            return
        quantity, price, _ = self.futures_api.get_order_execution(
            str(entry.order_id), self.exchange_symbol
        )
        if quantity <= 0:
            return
        entry.qty, entry.price, entry.status = quantity, price, OrderStatus.FILLED
        bot.deal.opening_price = price
        bot.deal.opening_qty = quantity
        bot.deal.current_position_qty = quantity
        bot.deal.base_order_size = quantity

    def record_exchange_fees(self) -> bool:
        """Record the fees of the paper fills, and the funding the position
        would have paid. False keeps the bot open to retry."""
        if not super().record_exchange_fees():
            return False
        bot = self.active_bot
        entry = next(o for o in bot.orders if o.deal_type == DealType.base_order)
        try:
            # The deal keeps the time the entry was submitted; funding starts
            # when it filled.
            _, _, filled_at = self.futures_api.get_order_execution(
                str(entry.order_id), self.exchange_symbol
            )
            funding = self.futures_api.position_funding(
                self.exchange_symbol,
                bot.position,
                bot.deal.closing_qty,
                bot.deal.opening_price,
                filled_at,
                bot.deal.closing_timestamp,
            )
        except Exception:
            logging.warning("Could not read funding of bot %s", bot.id, exc_info=True)
            return False
        self.controller.record_funding(bot.id, funding)
        return True
