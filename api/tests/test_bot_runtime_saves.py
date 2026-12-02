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
        "dynamic_trailing": True,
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
        update_parameters=Mock(return_value=bot),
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
                    enable_dynamic_trailing=True,
                )
            ),
        )
    )

    refreshed = client.get(f"/bot/{bot.id}").json()["data"]
    assert refreshed["stop_loss"] == 2.5
    assert refreshed["trailing_profit"] == 4.0
    assert refreshed["trailing_deviation"] == 1.25
    assert refreshed["dynamic_trailing"] is True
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
    assert refreshed["take_profit"] == 0
    assert refreshed["trailing_deviation"] == 1.65
