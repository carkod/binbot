from collections.abc import Iterator
from uuid import uuid4

import pytest
from pybinbot import BotBase, BotUpdate, MarketType, Position, Status
from sqlmodel import Session

from api.databases.crud.bot_crud import BotEditRejected, BotTableCrud
from api.databases.tables.bot_table import BotTable


@pytest.fixture
def crud(create_test_tables) -> Iterator[BotTableCrud]:
    """Live CRUD whose bots are removed after the test: the database is shared."""
    created: list[str] = []

    class Recording(BotTableCrud):
        def create(self, data: BotBase) -> BotTable:
            bot = super().create(data)
            created.append(str(bot.id))
            return bot

    with Session(create_test_tables) as session:
        yield Recording(session)
        BotTableCrud(session).delete(created)


@pytest.mark.parametrize("status", [Status.active, Status.pending])
@pytest.mark.parametrize(
    "change",
    [
        {"pair": "OTHERUSDCM"},
        {"market_type": MarketType.SPOT},
        {"position": Position.short},
    ],
)
def test_a_started_trade_cannot_move_to_another_market(crud, status, change):
    pair = f"PAIR-{uuid4()}"
    bot_id = str(
        crud.create(
            BotBase(pair=pair, market_type=MarketType.FUTURES, status=status)
        ).id
    )
    # The entry order has been sent.
    session = crud._external_session
    row = session.get(BotTable, crud.get_one(bot_id=bot_id).id)
    row.deal.entry_client_oid = str(uuid4())
    session.commit()

    with pytest.raises(BotEditRejected, match="cannot change"):
        crud.update_configuration(bot_id, BotUpdate(**change))

    kept = crud.update_configuration(bot_id, BotUpdate(pair=pair))
    assert (kept.pair, kept.market_type) == (pair, MarketType.FUTURES)


def test_a_bot_that_has_not_traded_can_change_pair(crud):
    bot = crud.create(BotBase(pair=f"PAIR-{uuid4()}"))
    other = f"PAIR-{uuid4()}"

    edited = crud.update_configuration(str(bot.id), BotUpdate(pair=other))

    assert edited.pair == other


def test_a_pending_bot_without_an_order_cannot_change_pair(crud):
    """Such a bot counts as open, so it could double up on an occupied pair."""
    pair = f"PAIR-{uuid4()}"
    bot = crud.create(BotBase(pair=pair, status=Status.pending))

    with pytest.raises(BotEditRejected, match="cannot change"):
        crud.update_configuration(str(bot.id), BotUpdate(pair="OCCUPIEDUSDCM"))

    assert crud.get_one(bot_id=str(bot.id)).pair == pair
