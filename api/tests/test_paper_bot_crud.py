"""Paper trading bots live in their own tables: paper CRUD never reads or
writes live bots, and live CRUD never sees paper bots."""

from uuid import uuid4

import pytest
from pybinbot import (
    BinbotErrors,
    BotBase,
    BotModel,
    BotUpdate,
    DealType,
    ExchangeId,
    MarketType,
    OrderModel,
    OrderStatus,
    Position,
    RecoveryParams,
    Status,
)
from sqlmodel import Session, col, func, select

from api.databases.crud.autotrade_crud import AutotradeCrud, PaperAutotradeCrud
from api.databases.crud.bot_crud import BotTableCrud
from api.databases.crud.paper_bot_crud import PaperBotCrud
from api.databases.tables.bot_table import BotTable, PaperBotTable
from api.databases.tables.deal_table import DealTable, PaperDealTable
from api.databases.tables.order_table import ExchangeOrderTable, PaperOrderTable
from api.databases.tables.recovery_bot_table import RecoveryBotTable


def count(session: Session, table) -> int:
    return session.exec(select(func.count()).select_from(table)).one()


def order(order_id: str, pair: str) -> OrderModel:
    return OrderModel(
        order_id=order_id,
        order_type="limit",
        time_in_force="GTC",
        pair=pair,
        order_side="buy",
        deal_type=DealType.base_order,
        status=OrderStatus.FILLED,
        price=7.35,
        qty=43,
    )


def test_paper_bot_is_stored_only_in_paper_tables(create_test_tables):
    pair = f"PAPER-{uuid4()}"
    with Session(create_test_tables) as session:
        live_counts = (count(session, BotTable), count(session, DealTable))

        paper = PaperBotCrud(session).create(BotBase(pair=pair, status=Status.active))

        assert isinstance(paper, PaperBotTable)
        assert isinstance(paper.deal, PaperDealTable)
        assert session.get(PaperDealTable, paper.deal_id) is not None
        assert (count(session, BotTable), count(session, DealTable)) == live_counts
        with pytest.raises(BinbotErrors, match="Bot not found"):
            BotTableCrud(session).get_one(bot_id=str(paper.id))


def test_paper_bot_trades_where_the_paper_settings_say(create_test_tables):
    with Session(create_test_tables) as session:
        paper = PaperBotCrud(session).create(BotBase(pair=f"PAPER-{uuid4()}"))
        live = BotTableCrud(session).create(BotBase(pair=f"LIVE-{uuid4()}"))

        assert PaperAutotradeCrud(session).get_settings().base_order_size == 25
        assert AutotradeCrud(session).get_settings().base_order_size == 15
    assert paper.exchange_id == ExchangeId.HYPERLIQUID
    assert live.exchange_id == ExchangeId.KUCOIN


def test_same_pair_resolves_to_its_own_table(create_test_tables):
    pair = f"BOTH-{uuid4()}"
    with Session(create_test_tables) as session:
        live = BotTableCrud(session).create(BotBase(pair=pair, status=Status.active))
        paper = PaperBotCrud(session).create(BotBase(pair=pair, status=Status.active))

        assert BotTableCrud(session).get_one(symbol=pair).id == live.id
        assert PaperBotCrud(session).get_one(symbol=pair).id == paper.id
        active_live = BotTableCrud(session).get_active_for_symbol(pair)
        active_paper = PaperBotCrud(session).get_active_for_symbol(pair)
        assert active_live is not None and active_live.id == live.id
        assert active_paper is not None and active_paper.id == paper.id
        assert paper.id not in {bot.id for bot in BotTableCrud(session).get()}
        assert live.id not in {bot.id for bot in PaperBotCrud(session).get()}


def test_active_pairs_are_kept_apart(create_test_tables):
    live_pair = f"LIVE-{uuid4()}"
    paper_pair = f"PAPER-{uuid4()}"
    with Session(create_test_tables) as session:
        BotTableCrud(session).create(BotBase(pair=live_pair, status=Status.active))
        PaperBotCrud(session).create(BotBase(pair=paper_pair, status=Status.pending))

        live_pairs = BotTableCrud(session).get_active_pairs()
        paper_pairs = PaperBotCrud(session).get_active_pairs()

    assert live_pair in live_pairs and paper_pair not in live_pairs
    assert paper_pair in paper_pairs and live_pair not in paper_pairs


def test_paper_save_writes_paper_orders_and_leaves_live_orders(create_test_tables):
    pair = f"ORDERS-{uuid4()}"
    # An exchange order id can repeat across tables: the simulated exchange
    # makes its own ids.
    order_id = f"shared-{uuid4()}"
    with Session(create_test_tables) as session:
        live_crud = BotTableCrud(session)
        live = BotModel.dump_from_table(
            live_crud.create(BotBase(pair=pair, status=Status.active))
        )
        live.orders.append(order(order_id, pair))
        live_crud.save(live)

        paper_crud = PaperBotCrud(session)
        paper = BotModel.dump_from_table(
            paper_crud.create(BotBase(pair=pair, status=Status.active))
        )
        paper.orders.append(order(order_id, pair).model_copy(update={"price": 9.0}))
        paper.deal.opening_price = 9.0
        saved = paper_crud.save(paper)

        assert [row.price for row in saved.orders] == [9.0]
        assert saved.deal.opening_price == 9.0
        paper_order = session.exec(
            select(PaperOrderTable).where(PaperOrderTable.order_id == order_id)
        ).one()
        live_order = session.exec(
            select(ExchangeOrderTable).where(ExchangeOrderTable.order_id == order_id)
        ).one()
        assert paper_order.bot_id == paper.id and paper_order.price == 9.0
        assert live_order.bot_id == live.id and live_order.price == 7.35
        assert paper_crud.get_order(order_id).bot_id == paper.id
        assert live_crud.get_order(order_id).bot_id == live.id


def test_paper_configuration_edit_and_logs_leave_live_bot_alone(create_test_tables):
    pair = f"EDIT-{uuid4()}"
    with Session(create_test_tables) as session:
        live = BotTableCrud(session).create(BotBase(pair=pair, stop_loss=2))
        paper_crud = PaperBotCrud(session)
        paper = paper_crud.create(BotBase(pair=pair, stop_loss=2))

        edited = paper_crud.update_configuration(
            str(paper.id), BotUpdate(stop_loss=4, recovery_params=None)
        )
        paper_crud.update_logs("paper only", edited)

        assert edited.stop_loss == 4
        assert paper_crud.get_one(bot_id=str(paper.id)).logs[-1].endswith("paper only")
        stored_live = BotTableCrud(session).get_one(bot_id=str(live.id))
        assert stored_live.stop_loss == 2
        assert stored_live.logs == []


def test_paper_delete_never_deletes_a_live_bot(create_test_tables):
    pair = f"DELETE-{uuid4()}"
    with Session(create_test_tables) as session:
        live = BotTableCrud(session).create(BotBase(pair=pair))
        paper = PaperBotCrud(session).create(BotBase(pair=pair))

        PaperBotCrud(session).delete([str(live.id), str(paper.id)])

        assert session.get(BotTable, live.id) is not None
        assert session.get(PaperBotTable, paper.id) is None


def test_completing_a_paper_bot_opens_no_recovery_bot(create_test_tables):
    pair = f"RECOVERY-{uuid4()}"
    with Session(create_test_tables) as session:
        crud = PaperBotCrud(session)
        source = BotModel.dump_from_table(
            crud.create(
                BotBase(
                    pair=pair,
                    market_type=MarketType.FUTURES,
                    status=Status.active,
                    recovery_params=RecoveryParams(),
                )
            )
        )
        source.deal.closing_qty = 101
        source.deal.closing_price = 98
        source.deal.current_position_qty = 0
        recovery = BotBase(
            pair=pair,
            market_type=MarketType.FUTURES,
            status=Status.pending,
            position=Position.short,
            recovery_params=RecoveryParams(
                reversal_path="recovery",
                source_bot_id=source.id,
                source_close_order_id="stop-1",
            ),
        )
        recovery_rows = count(session, RecoveryBotTable)

        completed = crud.complete_with_recovery(source, recovery)

        assert completed.id == source.id
        assert completed.status == Status.completed
        assert completed.deal.closing_price == 98
        assert count(session, RecoveryBotTable) == recovery_rows
        for table in (PaperBotTable, BotTable):
            assert (
                session.exec(
                    select(table).where(
                        table.pair == pair, col(table.status) == Status.pending
                    )
                ).all()
                == []
            )
