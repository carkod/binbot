"""Runtime reconciliation must not restore configuration read before a manual edit."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from pybinbot import (
    BinanceKlineIntervals,
    BotBase,
    BotModel,
    DealType,
    MarketType,
    OrderModel,
    OrderStatus,
    Position,
    Status,
)

from api.databases.crud.bot_crud import BotTableCrud
from api.exchange_apis.kucoin.futures.futures_deal import KucoinPositionDeal
from api.exchange_apis.kucoin.futures.utils import stop_loss_base_price
from api.tools.price_grid import protective_stop_price
from streaming.futures_position import FuturesPosition
from api.databases.tables.order_table import ExchangeOrderTable
from api.exchange_apis.kucoin.futures.position_sizing import DynamicPositionSizing
from streaming.base import BaseStreaming
from streaming.context_evaluator import LifecycleEvaluation
from streaming.lifecycle import Lifecycle
from streaming.strategies.base import (
    LifecycleParameterUpdate,
    LifecyclePolicy,
    LifecycleSignal,
)


@pytest.fixture
def runtime_bot(create_test_tables):
    crud = BotTableCrud()
    row = crud.create(
        BotBase(
            pair="RUNTIMETESTUSDTM",
            name="terminal",
            market_type=MarketType.FUTURES,
            position=Position.short,
            status=Status.active,
            stop_loss=3,
            trailing=True,
            trailing_profit=2.3,
            trailing_deviation=2.8,
        )
    )
    yield row
    crud.delete([str(row.id)])


@pytest.mark.parametrize("as_table", [False, True])
def test_runtime_save_keeps_manual_settings_and_persists_execution_state(
    client: TestClient, runtime_bot, as_table: bool
):
    controller = BotTableCrud(runtime_only=True)
    older_tick = controller.get_one(bot_id=str(runtime_bot.id))
    if not as_table:
        older_tick = BotModel.dump_from_table(older_tick)
    payload = BotBase.model_validate(older_tick.model_dump()).model_dump(mode="json")
    changes = {
        "stop_loss": 4.0,
        "trailing_profit": 3.5,
        "trailing_deviation": 1.65,
        "fiat_order_size": 21.0,
        "futures_leverage": 3,
        "take_profit": 5.0,
    }
    response = client.put(f"/bot/{runtime_bot.id}", json={**payload, **changes})
    assert response.status_code == 200
    assert response.json()["error"] == 0

    older_tick.status = Status.completed
    if isinstance(older_tick, BotModel):
        older_tick.add_log("Tick reconciled a fill")
    else:
        older_tick.logs.append("Tick reconciled a fill")
    older_tick.deal.current_price = 7.35
    older_tick.deal.current_position_qty = 0
    order = OrderModel(
        order_id=f"runtime-fill-{runtime_bot.id}",
        order_type="limit",
        time_in_force="GTC",
        pair=older_tick.pair,
        order_side="buy",
        deal_type=DealType.stop_loss,
        status=OrderStatus.FILLED,
        price=7.35,
        qty=43,
    )
    if isinstance(older_tick, BotModel):
        older_tick.orders.append(order)
    else:
        older_tick.orders.append(ExchangeOrderTable(**order.model_dump()))
    controller.save(older_tick)
    # A second save of the same working object must also preserve the edit.
    controller.save(older_tick)

    refreshed = client.get(f"/bot/{runtime_bot.id}").json()["data"]
    assert {field: refreshed[field] for field in changes} == changes
    assert refreshed["status"] == "completed"
    assert any("Tick reconciled a fill" in log for log in refreshed["logs"])
    assert refreshed["deal"]["current_price"] == 7.35
    assert refreshed["deal"]["current_position_qty"] == 0
    assert refreshed["orders"][0]["order_id"] == order.order_id
    assert refreshed["orders"][0]["status"] == "FILLED"


def test_strategy_save_writes_only_the_configuration_it_changes(
    client: TestClient, runtime_bot
):
    controller = BotTableCrud(runtime_only=True)
    bot = BotModel.dump_from_table(controller.get_one(bot_id=str(runtime_bot.id)))
    payload = BotBase.model_validate(bot.model_dump()).model_dump(mode="json")
    assert (
        client.put(f"/bot/{bot.id}", json={**payload, "fiat_order_size": 24.0}).json()[
            "error"
        ]
        == 0
    )
    execution = SimpleNamespace(
        active_bot=bot,
        controller=controller,
        open_deal=Mock(return_value=bot),
    )
    lifecycle = Lifecycle(
        cast(Any, execution),
        cast(
            BaseStreaming,
            SimpleNamespace(interval=BinanceKlineIntervals.fifteen_minutes),
        ),
    )
    lifecycle._apply_strategy_signal(
        LifecycleEvaluation(
            policy=LifecyclePolicy(),
            signal=LifecycleSignal(
                parameter_update=LifecycleParameterUpdate(
                    stop_loss=2.5,
                    trailing_profit=4.0,
                    trailing_deviation=1.25,
                )
            ),
        )
    )

    refreshed = client.get(f"/bot/{bot.id}").json()["data"]
    assert refreshed["stop_loss"] == 2.5
    assert refreshed["trailing_profit"] == 4.0
    assert refreshed["trailing_deviation"] == 1.25
    assert refreshed["fiat_order_size"] == 24.0


def test_sizing_fallback_saves_its_configuration_without_restoring_old_exit_params(
    client: TestClient, runtime_bot
):
    controller = BotTableCrud(runtime_only=True)
    bot = BotModel.dump_from_table(controller.get_one(bot_id=str(runtime_bot.id)))
    bot.dynamic_position_sizing = True
    bot.take_profit = 5.0
    payload = BotBase.model_validate(bot.model_dump()).model_dump(mode="json")
    assert (
        client.put(
            f"/bot/{bot.id}",
            json={**payload, "trailing_deviation": 1.65, "take_profit": 5.0},
        ).json()["error"]
        == 0
    )
    execution = SimpleNamespace(
        active_bot=bot,
        controller=controller,
        recompute_derived_prices=Mock(),
        reconcile_exchange_sl=Mock(),
    )

    DynamicPositionSizing(cast(Any, execution)).fallback("insufficient funds")

    refreshed = client.get(f"/bot/{bot.id}").json()["data"]
    assert refreshed["dynamic_position_sizing"] is False
    assert refreshed["trailing"] is True
    assert refreshed["trailing_deviation"] == 1.65


def test_updated_at_moves_only_when_a_save_changes_the_bot(runtime_bot, monkeypatch):
    clock = iter([1_000.0, 2_000.0, 3_000.0])
    monkeypatch.setattr("api.databases.crud.bot_crud.timestamp", lambda: next(clock))
    controller = BotTableCrud(runtime_only=True)
    created_at = controller.get_one(bot_id=str(runtime_bot.id)).updated_at
    tick = BotModel.dump_from_table(controller.get_one(bot_id=str(runtime_bot.id)))

    controller.save(tick)
    assert controller.get_one(bot_id=str(runtime_bot.id)).updated_at == created_at

    tick.deal.current_price = 7.35
    controller.save(tick)
    assert controller.get_one(bot_id=str(runtime_bot.id)).updated_at == 1_000.0

    tick.orders.append(
        OrderModel(
            order_id=f"updated-at-{runtime_bot.id}",
            order_type="limit",
            time_in_force="GTC",
            pair=tick.pair,
            order_side="buy",
            deal_type=DealType.base_order,
            status=OrderStatus.NEW,
            price=7.35,
            qty=43,
        )
    )
    controller.save(tick)
    assert controller.get_one(bot_id=str(runtime_bot.id)).updated_at == 2_000.0

    tick.orders[0].status = OrderStatus.FILLED
    controller.save(tick)
    assert controller.get_one(bot_id=str(runtime_bot.id)).updated_at == 3_000.0


def test_stale_snapshot_does_not_rewind_updated_at(runtime_bot, monkeypatch):
    monkeypatch.setattr("api.databases.crud.bot_crud.timestamp", lambda: 5_000.0)
    crud = BotTableCrud()
    stale = BotModel.dump_from_table(crud.get_one(bot_id=str(runtime_bot.id)))
    fresh = BotModel.dump_from_table(crud.get_one(bot_id=str(runtime_bot.id)))
    fresh.deal.current_price = 7.35
    crud.save(fresh)

    stale.updated_at = 1.0
    crud.save(stale)

    assert crud.get_one(bot_id=str(runtime_bot.id)).updated_at == 5_000.0


@pytest.fixture
def planned_entry_bot(create_test_tables):
    crud = BotTableCrud()
    row = crud.create(
        BotBase(
            pair="PLANNEDTESTUSDTM",
            name="agent",
            market_type=MarketType.FUTURES,
            position=Position.long,
            status=Status.pending,
            entry_price=100,
            stop_loss=2,
        )
    )
    yield row
    crud.delete([str(row.id)])


def test_budgeted_stop_loss_survives_a_reload_after_activation(planned_entry_bot):
    """A planned 100 entry with a 2% budgeted stop stops at 98 after any reload."""
    controller = BotTableCrud(runtime_only=True)
    execution = cast(Any, KucoinPositionDeal.__new__(KucoinPositionDeal))
    execution.active_bot = BotModel.dump_from_table(
        controller.get_one(bot_id=str(planned_entry_bot.id))
    )
    execution.controller = controller

    def open_deal():
        execution.active_bot.status = Status.active
        controller.save(execution.active_bot)
        return execution.active_bot

    execution.open_deal = open_deal
    position = cast(Any, FuturesPosition.__new__(FuturesPosition))
    position.execution = execution

    position._activate_filled_base_order(
        OrderModel(
            order_id="planned-entry-fill",
            order_type="limit",
            pair="PLANNEDTESTUSDTM",
            timestamp=1,
            order_side="buy",
            qty=10,
            price=100.5,
            status=OrderStatus.FILLED,
            time_in_force="GTC",
            deal_type=DealType.base_order,
        )
    )

    reloaded = BotModel.dump_from_table(
        BotTableCrud().get_one(bot_id=str(planned_entry_bot.id))
    )
    assert reloaded.deal.opening_price == 100.5
    assert reloaded.stop_loss == 2
    assert protective_stop_price(stop_loss_base_price(reloaded), 2, 1, 0.01) == 98
