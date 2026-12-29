from typing import Any, cast
from uuid import UUID

from pybinbot import BotBase, BotModel, RecoveryParams, SaveBotError, Status
from sqlalchemy.orm import QueryableAttribute
from sqlmodel import Session

from api.databases.crud.autotrade_crud import PaperAutotradeCrud
from api.databases.crud.bot_crud import BotCrudBase
from api.databases.tables.bot_table import PaperBotTable
from api.databases.tables.deal_table import PaperDealTable
from api.databases.tables.order_table import PaperOrderTable
from api.databases.utils import get_db_session

# Deal with SQLModel vs mypy issues
PAPER_BOT_DEAL_REL = cast(QueryableAttribute[Any], PaperBotTable.deal)
PAPER_BOT_ORDERS_REL = cast(QueryableAttribute[Any], PaperBotTable.orders)


class PaperBotCrud(BotCrudBase[PaperBotTable, PaperDealTable, PaperOrderTable]):
    """
    CRUD for paper trading bots: the paper_bot, paper_deal and paper_order
    tables. It never reads or writes the live tables.

    Paper bots never open recovery bots, so they have no recovery link.
    """

    bot_table = PaperBotTable
    deal_table = PaperDealTable
    order_table = PaperOrderTable
    settings_crud = PaperAutotradeCrud
    eager_loads = (PAPER_BOT_DEAL_REL, PAPER_BOT_ORDERS_REL)

    def apply_recovery_params(
        self,
        s: Session,
        bot_row: PaperBotTable,
        recovery_params: RecoveryParams | None,
    ) -> bool:
        """Paper bots have no recovery link, so there is nothing to store."""
        return False

    def complete_with_recovery(
        self, source: BotModel, recovery: BotBase
    ) -> PaperBotTable:
        """Complete the source alone: paper bots never open a recovery bot.

        Streaming runs the same exit path for paper and live bots, so it
        hands over a recovery bot here too. It is not created.
        """
        source.status = Status.completed
        return self.save(source)

    def record_funding(self, bot_id: UUID, funding: float) -> None:
        """Set the funding of the bot's position: positive was received."""
        with get_db_session(self._external_session) as s:
            row = s.get(PaperBotTable, UUID(str(bot_id)))
            if row is None:
                raise SaveBotError("Bot not found")
            row.deal.total_funding = funding
            s.add(row.deal)
            if self._commit:
                s.commit()
