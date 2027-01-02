from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from os import getenv
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pybinbot import (
    BinbotErrors,
    DealType,
    OrderModel,
    BotBase,
    BotModel,
    BotUpdate,
    EntryMode,
    ExchangeId,
    MarketType,
    OrderStatus,
    Status,
)
from sqlalchemy import text
from sqlmodel import Session, SQLModel, create_engine

from api.bots.routes import create_bot
from api.databases.crud.bot_crud import (
    BotEditRejected,
    BotTableCrud,
    LiveBotCapacityError,
)
from api.databases.tables.autotrade_table import AutotradeTable
from api.deals.conditional_entry import ConditionalEntry
from api.tests.test_kucoin_futures_contract_sizing import make_sizing_deal


@pytest.fixture
def live_capacity_db(tmp_path, monkeypatch, request):
    if getattr(request, "param", "sqlite") == "postgres":
        url = getenv("TEST_POSTGRES_URL")
        if not url:
            pytest.skip("Set TEST_POSTGRES_URL to test the cross-session capacity lock")
        schema = f"live_capacity_{uuid4().hex}"
        admin = create_engine(url)
        with admin.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {schema}"))
        engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
        # The production schema quotes this enum name in its migration.
        preparer = engine.dialect.identifier_preparer
        preparer.reserved_words = preparer.reserved_words | {"position"}
        # Model two processes: only the database lock coordinates these writes.
        monkeypatch.setattr("api.tools.utils._entry_lock", nullcontext())
    else:
        engine = create_engine(f"sqlite:///{tmp_path / 'capacity.db'}")
        admin = None
    try:
        SQLModel.metadata.create_all(engine)
        monkeypatch.setattr(
            "api.databases.utils.independent_session",
            lambda: Session(engine, expire_on_commit=False),
        )
        with Session(engine) as session:
            session.add(
                AutotradeTable(
                    id="autotrade_settings",
                    exchange_id=ExchangeId.KUCOIN,
                    max_active_autotrade_bots=1,
                )
            )
            session.commit()
        yield engine
    finally:
        engine.dispose()
        if admin is not None:
            with admin.begin() as connection:
                connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
            admin.dispose()


def create_candidate(engine, pair: str, *, status: Status, mode: EntryMode):
    with Session(engine) as session:
        return create_bot(
            BotBase(
                pair=pair,
                market_type=MarketType.FUTURES,
                status=status,
                entry_mode=mode,
                entry_price=10 if mode == EntryMode.conditional_limit else None,
            ),
            session,
            Mock(),
        )


@pytest.mark.parametrize("live_capacity_db", ["sqlite", "postgres"], indirect=True)
def test_pending_creation_and_activation_compete_for_one_live_slot(live_capacity_db):
    engine = live_capacity_db
    candidate = create_candidate(
        engine, "AGENTUSDTM", status=Status.inactive, mode=EntryMode.conditional_limit
    )
    assert isinstance(candidate.data, BotModel)
    execution = make_sizing_deal(fiat_order_size=100, multiplier=1)
    execution.active_bot = candidate.data
    execution.controller = BotTableCrud()
    entry = ConditionalEntry(execution)
    start = Barrier(2)

    def arm_agent():
        start.wait(timeout=5)
        try:
            return entry.arm().status == Status.pending
        except LiveBotCapacityError:
            return False

    def create_pending_strategy():
        start.wait(timeout=5)
        response = create_candidate(
            engine,
            "STRATEGYUSDTM",
            status=Status.pending,
            mode=EntryMode.conditional_limit,
        )
        assert response.error == 0 or "Active bot limit reached" in response.message
        return response.error == 0

    with ThreadPoolExecutor(max_workers=2) as executor:
        agent = executor.submit(arm_agent)
        strategy = executor.submit(create_pending_strategy)
        assert sum((agent.result(timeout=10), strategy.result(timeout=10))) == 1

    occupied_pairs = BotTableCrud().get_active_pairs()
    assert len(occupied_pairs) == 1
    execution.active_bot = BotModel.dump_from_table(
        BotTableCrud().get_one(symbol=occupied_pairs[0])
    )
    assert entry.arm().status == Status.pending


def test_immediate_activation_checks_live_capacity_before_exchange_submission(
    live_capacity_db,
):
    engine = live_capacity_db
    incumbent = create_candidate(
        engine, "STRATEGYUSDTM", status=Status.pending, mode=EntryMode.conditional_limit
    )
    assert incumbent.error == 0
    candidate = create_candidate(
        engine, "AGENTUSDTM", status=Status.inactive, mode=EntryMode.immediate
    )
    assert isinstance(candidate.data, BotModel)
    execution = make_sizing_deal(fiat_order_size=100, multiplier=1)
    execution.active_bot = candidate.data
    execution.controller = BotTableCrud()
    execution.submit_entry_order = Mock()

    with pytest.raises(LiveBotCapacityError, match="Active bot limit reached"):
        execution.base_order()

    execution.submit_entry_order.assert_not_called()
    assert BotTableCrud().get_active_pairs() == ["STRATEGYUSDTM"]


@pytest.mark.parametrize("live_capacity_db", ["sqlite", "postgres"], indirect=True)
def test_live_status_edit_requires_a_slot_only_for_new_entrants(live_capacity_db):
    engine = live_capacity_db
    incumbent = create_candidate(
        engine, "STRATEGYUSDTM", status=Status.pending, mode=EntryMode.immediate
    )
    candidate = create_candidate(
        engine, "AGENTUSDTM", status=Status.inactive, mode=EntryMode.immediate
    )
    assert isinstance(incumbent.data, BotModel)
    assert isinstance(candidate.data, BotModel)
    crud = BotTableCrud()

    with pytest.raises(BotEditRejected, match="Active bot limit reached"):
        crud.update_configuration(
            str(candidate.data.id), BotUpdate(status=Status.pending)
        )

    updated = crud.update_configuration(
        str(incumbent.data.id), BotUpdate(status=Status.active)
    )
    assert updated.status == Status.active
    assert crud.get_active_pairs() == ["STRATEGYUSDTM"]


@pytest.mark.parametrize(
    "order_status",
    [OrderStatus.CANCELED, OrderStatus.EXPIRED, OrderStatus.REJECTED],
)
def test_retrying_an_unfilled_finished_entry_takes_no_live_slot(
    live_capacity_db, order_status
):
    engine = live_capacity_db
    candidate = create_candidate(
        engine, "AGENTUSDTM", status=Status.inactive, mode=EntryMode.immediate
    )
    incumbent = create_candidate(
        engine, "STRATEGYUSDTM", status=Status.pending, mode=EntryMode.immediate
    )
    assert incumbent.error == 0
    assert isinstance(candidate.data, BotModel)
    execution = make_sizing_deal(fiat_order_size=100, multiplier=1)
    execution.active_bot = candidate.data
    execution.active_bot.status = Status.error
    execution.active_bot.orders.append(
        OrderModel(
            order_id="entry-1",
            order_type="limit",
            pair="AGENTUSDTM",
            order_side="buy",
            qty=0,
            price=0,
            time_in_force="GTC",
            timestamp=1,
            status=order_status,
            deal_type=DealType.base_order,
        )
    )
    execution.controller = BotTableCrud()
    execution.controller.save(execution.active_bot)

    with pytest.raises(BinbotErrors, match="ended without a fill"):
        execution.open_deal()

    assert execution.active_bot.status == Status.error
    assert BotTableCrud().get_active_pairs() == ["STRATEGYUSDTM"]
