"""Execution, coverage and persistence contracts for the central collector."""

import asyncio
import os
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from functools import partial
from importlib import import_module
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session

from api.charts.routes import charts_blueprint
from api.databases.crud.cvd_crud import query_cvd_symbol
from api.databases.tables.cvd_table import (
    HYPERLIQUID_SOURCE,
    KUCOIN_SOURCE,
    CvdBucketTable,
)
from api.databases.tables.autotrade_table import AutotradeTable
from pybinbot import ExchangeId
from api.databases.utils import get_session
from cronjobs.cvd import collector
from cronjobs.cvd.contracts import Universe, discover_contracts, load_contracts
from cronjobs.cvd.flow import Flow, handle_message
from cronjobs.cvd.hyperliquid import handle_trades, stream_trades
from api.databases.crud.cvd_crud import acquire_cvd_owner, save_cvd_checkpoint
from cronjobs.cvd.storage import restore
from cronjobs.cvd.kucoin_futures import stream_executions

# UTC aligned exchange minute, far above seconds/milliseconds timestamp ranges.
START = 1_790_000_040


def flow_at_start(contracts=None):
    flow = Flow(contracts or {"SOLUSDTM": 0.1}, START * 1_000_000_000)
    flow.acknowledged = {symbol: START - 1 for symbol in flow.contracts}
    flow.tick(START)
    return flow


def execution(symbol="SOLUSDTM", trade_id="1", side="buy", second=1):
    return {
        "symbol": symbol,
        "tradeId": trade_id,
        "side": side,
        "price": "71.738",
        "size": 4,
        "ts": (START + second) * 1_000_000_000,
    }


def test_execution_uses_taker_side_contract_multiplier_and_symbol_qualified_ids():
    flow = flow_at_start({"SOLUSDTM": 0.1, "OTHERUSDTM": 0.01})
    assert flow.trade(execution(), START + 2)
    assert not flow.trade(execution(), START + 2)
    assert flow.trade(execution(symbol="OTHERUSDTM"), START + 2)
    assert flow.trade(execution(trade_id="2", side="sell"), START + 2)
    assert flow.minutes[START].symbols["SOLUSDTM"].buy == pytest.approx(28.6952)
    assert flow.minutes[START].symbols["SOLUSDTM"].sell == pytest.approx(28.6952)
    assert flow.minutes[START].symbols["OTHERUSDTM"].buy == pytest.approx(2.86952)


def test_execution_ids_stay_deduplicated_across_minutes_until_retention_expires():
    flow = flow_at_start()
    assert flow.trade(execution(trade_id=1, second=59), START + 59)
    assert not flow.trade(execution(trade_id="1", second=60), START + 60)
    assert flow.trade(execution(trade_id="001", second=60), START + 60)
    assert flow.seen_count == 2
    assert flow.rejected == 0

    flow.prune(START + 180)
    assert flow.seen_count == 2
    flow.prune(START + 181)
    assert flow.seen_count == 1
    assert not flow.trade(execution(trade_id="001", second=181), START + 181)
    assert flow.trade(execution(trade_id="new", second=181), START + 181)
    assert flow.seen_count == 2
    flow.prune(START + 361)
    assert flow.seen_count == 0
    assert not flow.seen


def test_execution_safety_cap_releases_capacity_after_persisted_minutes_expire(
    monkeypatch,
):
    monkeypatch.setattr("cronjobs.cvd.flow.MAX_SEEN_TRADES", 2)
    flow = flow_at_start()
    assert flow.trade(execution(trade_id="first"), START + 2)
    assert flow.trade(execution(trade_id="second", second=61), START + 61)
    assert not flow.trade(execution(trade_id="over-cap", second=61), START + 61)
    assert flow.rejected == 1
    assert not flow.trade(execution(trade_id="second", second=62), START + 62)
    assert flow.rejected == 1
    assert flow.trades == flow.seen_count == 2

    flow.prune(START + 181)
    assert flow.seen_count == 1
    assert flow.trade(execution(trade_id="next", second=181), START + 181)
    assert flow.seen_count == 2
    assert flow.minutes[START + 60].symbols["SOLUSDTM"].buy == pytest.approx(28.6952)
    assert flow.minutes[START + 180].symbols["SOLUSDTM"].buy == pytest.approx(28.6952)


@pytest.mark.parametrize(
    "overrides",
    [
        {"ts": 1_790_000_040},
        {"ts": 1_790_000_040_000},
        {"ts": (START + 9) * 10**9},
        {"ts": "NaN"},
        {"size": -1},
        {"size": 0.5},
        {"price": "nan"},
        {"price": "inf"},
        {"side": "unknown"},
        {"tradeId": None},
        {"symbol": "unknown"},
    ],
)
def test_untrusted_or_future_executions_are_rejected(overrides):
    flow = flow_at_start()
    assert not flow.trade(execution() | overrides, START + 2)
    assert flow.rejected == 1
    assert flow.minutes[START].symbols["SOLUSDTM"].buy == 0


def test_minute_boundary_late_arrival_and_finalization():
    flow = flow_at_start()
    flow.tick(START + 60)
    assert flow.trade(execution(second=60), START + 60)
    assert flow.trade(execution(trade_id="late", second=59), START + 121)
    assert flow.minutes[START + 60].symbols["SOLUSDTM"].buy > 0
    assert flow.minutes[START].symbols["SOLUSDTM"].buy > 0
    assert not flow.trade(execution(trade_id="too-late", second=1), START + 122)
    assert not flow.snapshot(START + 179)[0]["finalized"]
    assert flow.snapshot(START + 180)[0]["finalized"]
    flow.prune(START + 181)
    assert START not in flow.seen


def test_quiet_acknowledged_market_differs_from_disconnected_market():
    flow = flow_at_start({"A": 0.1, "B": 0.01})
    flow.disconnect(["B"], START + 20)
    rows = {row["symbol"]: row for row in flow.snapshot(START + 40)}
    assert rows["A"]["buy"] == rows["A"]["sell"] == 0
    assert rows["A"]["covered"] and not rows["B"]["covered"]
    flow.acknowledged["B"] = START + 30
    for second in range(10, 81, 10):
        flow.tick(START + second)
    assert not flow.minutes[START].symbols["B"].covered
    assert flow.minutes[START + 60].symbols["B"].covered


@pytest.mark.parametrize("last_second,resumed_second", [(10, 40), (50, 135)])
@pytest.mark.parametrize("disconnected", [False, True])
def test_scheduler_stall_marks_gaps_and_recovers_future_coverage(
    last_second, resumed_second, disconnected
):
    flow = flow_at_start({"A": 0.1, "B": 0.01})
    if disconnected:
        flow.disconnect(["B"], START + 5)
    for second in range(10, last_second + 1, 10):
        flow.tick(START + second)
    flow.tick(START + resumed_second)
    affected_minutes = list(flow.minutes)
    for minute in affected_minutes:
        assert not flow.minutes[minute].symbols["A"].covered
        assert not flow.minutes[minute].symbols["B"].covered
    assert "A" in flow.acknowledged
    assert ("B" not in flow.acknowledged) == disconnected
    next_minute = resumed_second // 60 * 60 + 60
    for second in range(resumed_second + 10, next_minute + 11, 10):
        flow.tick(START + second)
    for minute in affected_minutes:
        assert not flow.minutes[minute].symbols["A"].covered
    recovered = flow.minutes[START + next_minute]
    assert recovered.symbols["A"].covered
    assert recovered.symbols["B"].covered == (not disconnected)
    covered = {
        row["symbol"]
        for row in flow.snapshot(START + next_minute)
        if row["minute"] == START + next_minute and row["covered"]
    }
    assert covered == ({"A"} if disconnected else {"A", "B"})


def test_acknowledgement_and_invalid_payload_coverage():
    flow = flow_at_start()
    flow.disconnect(["SOLUSDTM"], START)
    pending = {"sub": ("SOLUSDTM", 0.0)}
    with patch("cronjobs.cvd.flow.time.time", return_value=START + 1):
        handle_message(flow, {"type": "ack", "id": "sub"}, pending, ["SOLUSDTM"])
    assert not pending
    assert flow.acknowledged["SOLUSDTM"] == START + 1
    with pytest.raises(ValueError):
        handle_message(flow, {"type": "error"}, pending, ["SOLUSDTM"])
    for second in range(10, 71, 10):
        flow.tick(START + second)
    with patch("cronjobs.cvd.flow.time.time", return_value=START + 71):
        handle_message(
            flow,
            {
                "type": "message",
                "subject": "match",
                "topic": "/contractMarket/execution:SOLUSDTM",
                "data": execution(second=70) | {"price": "nan"},
            },
            pending,
            ["SOLUSDTM"],
        )
    assert not flow.minutes[START + 60].symbols["SOLUSDTM"].covered


def test_metadata_change_is_effective_next_minute_and_freezes_multiplier():
    flow = flow_at_start()
    flow.contracts = {"SOLUSDTM": 0.2, "NEW": 0.01}
    for second in range(10, 71, 10):
        flow.tick(START + second)
    assert "NEW" not in flow.minutes[START].symbols
    assert "NEW" in flow.minutes[START + 60].symbols
    assert flow.trade(execution(), START + 71)
    assert flow.trade(execution(trade_id="new", second=60), START + 71)
    assert flow.minutes[START + 60].symbols["SOLUSDTM"].buy == pytest.approx(
        2 * flow.minutes[START].symbols["SOLUSDTM"].buy
    )


def test_cvd_universe_contains_only_active_registered_linear_usdtm_contracts():
    contract = {
        "symbol": "SOLUSDTM",
        "status": "Open",
        "settleCurrency": "USDT",
        "isInverse": False,
        "multiplier": ".001",
    }
    assert discover_contracts(
        [
            contract,
            contract | {"symbol": "XBTUSDTM"},
            contract | {"symbol": "UNREGISTEREDUSDTM"},
            contract | {"symbol": "INVERSEUSDTM", "isInverse": True},
            contract | {"symbol": "CLOSEDUSDTM", "status": "Closed"},
            contract | {"symbol": "SOLUSDCM", "settleCurrency": "USDC"},
            contract | {"symbol": "WRONGUSDTM", "settleCurrency": "USDC"},
            contract | {"symbol": "SOL-USDT"},
        ],
        {
            "SOLUSDTM",
            "XBTUSDTM",
            "INVERSEUSDTM",
            "CLOSEDUSDTM",
            "SOLUSDCM",
            "WRONGUSDTM",
            "SOL-USDT",
        },
    ) == {"SOLUSDTM": 0.001, "XBTUSDTM": 0.001}


@pytest.mark.parametrize("fiat", ["USDT", "USDC", "BTC", "EUR"])
def test_cvd_load_keeps_usdtm_subscriptions_independent_of_autotrade_quote(
    monkeypatch, fiat
):
    settings = AutotradeTable(exchange_id=ExchangeId.KUCOIN, fiat=fiat)
    monkeypatch.setattr(
        "cronjobs.cvd.contracts.AutotradeCrud.get_settings", lambda self: settings
    )
    contracts = [
        {
            "symbol": "SOLUSDTM",
            "status": "Open",
            "settleCurrency": "USDT",
            "isInverse": False,
            "multiplier": "0.1",
        },
        {
            "symbol": "SOLUSDCM",
            "status": "Open",
            "settleCurrency": "USDC",
            "isInverse": False,
            "multiplier": "0.1",
        },
    ]
    with (
        patch("cronjobs.cvd.contracts.engine") as engine,
        patch("cronjobs.cvd.contracts.public_request", return_value=contracts),
    ):
        connection = engine.connect.return_value.__enter__.return_value
        connection.execute.return_value = [("SOLUSDTM", None), ("SOLUSDCM", None)]

        assert load_contracts().multipliers == {"SOLUSDTM": 0.1}


@pytest.fixture
def cvd_engine():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    getattr(CvdBucketTable, "__table__").create(engine)
    yield engine
    engine.dispose()


def test_frequent_checkpoints_refresh_live_data_and_preserve_unchanged_history(
    cvd_engine,
):
    flow = flow_at_start()
    for second in (0, 20, 40, 60):
        flow.tick(START + second)
    buckets = getattr(CvdBucketTable, "__table__")
    with cvd_engine.connect() as connection:
        save_cvd_checkpoint(connection, flow.snapshot(START + 60), START + 60)
        save_cvd_checkpoint(connection, flow.snapshot(START + 65), START + 65)
        rows = {
            row["minute"]: row
            for row in connection.execute(buckets.select()).mappings()
        }
        assert rows[START]["updated_at"].replace(tzinfo=timezone.utc) == (
            datetime.fromtimestamp(START + 60, timezone.utc)
        )
        assert rows[START + 60]["updated_at"].replace(tzinfo=timezone.utc) == (
            datetime.fromtimestamp(START + 65, timezone.utc)
        )
        connection.rollback()

        # A late execution still revises the closed minute immediately.
        assert flow.trade(execution(trade_id="late", second=59), START + 70)
        save_cvd_checkpoint(connection, flow.snapshot(START + 70), START + 70)
        row = (
            connection.execute(buckets.select().where(buckets.c.minute == START))
            .mappings()
            .one()
        )
        assert row["buy"] == pytest.approx(28.6952)
        assert row["updated_at"].replace(tzinfo=timezone.utc) == (
            datetime.fromtimestamp(START + 70, timezone.utc)
        )
        assert not row["finalized"]
        connection.rollback()

        # Coverage changes and finalization must also persist without new trades.
        flow.disconnect(["SOLUSDTM"], START + 1)
        save_cvd_checkpoint(connection, flow.snapshot(START + 180), START + 180)
        row = (
            connection.execute(buckets.select().where(buckets.c.minute == START))
            .mappings()
            .one()
        )
        assert row["finalized"]
        assert not row["covered"]
        assert row["updated_at"].replace(tzinfo=timezone.utc) == (
            datetime.fromtimestamp(START + 180, timezone.utc)
        )


def test_restart_fences_saved_future_minutes_per_symbol_and_allows_new_late_trades(
    cvd_engine,
):
    flow = flow_at_start({"SOLUSDTM": 0.1, "OTHERUSDTM": 0.1})
    assert flow.trade(execution(second=59), START + 58)
    assert flow.trade(execution(trade_id="future", second=60), START + 58)
    assert flow.trade(execution(symbol="OTHERUSDTM", second=57), START + 58)
    with Session(cvd_engine) as session:
        session.add_all(CvdBucketTable(**row) for row in flow.snapshot(START + 58))
        session.commit()
    restarted = Flow(flow.contracts, (START + 59) * 10**9)
    with cvd_engine.connect() as connection:
        restore(connection, restarted)
    assert not restarted.trade(execution(second=59), START + 60)
    assert not restarted.trade(execution(trade_id="future", second=60), START + 60)
    assert not restarted.trade(execution(trade_id="uncertain", second=60), START + 60)
    assert restarted.trade(execution(symbol="OTHERUSDTM", second=59), START + 60)
    assert restarted.trade(execution(trade_id="new", second=64), START + 64)
    assert restarted.trade(execution(trade_id="late", second=62), START + 65)
    assert not restarted.trade(execution(trade_id="late", second=62), START + 66)
    assert restarted.minutes[START + 60].symbols["SOLUSDTM"].buy == pytest.approx(
        3 * 28.6952
    )
    restarted.acknowledged = {symbol: START + 66 for symbol in flow.contracts}
    for second in range(70, 131, 10):
        restarted.tick(START + second)
    for minute in (START, START + 60):
        assert not restarted.minutes[minute].symbols["SOLUSDTM"].covered
    assert restarted.minutes[START + 120].symbols["SOLUSDTM"].covered


def test_migration_replays_on_new_and_partially_migrated_schemas():
    migration = import_module("api.alembic.versions.c8d71b9e204f_add_cvd_buckets")
    for partially_migrated in (False, True):
        engine = create_engine("sqlite://")
        with engine.begin() as connection:
            if partially_migrated:
                connection.execute(
                    text(
                        "CREATE TABLE cvd_bucket (source VARCHAR(32), symbol VARCHAR(64), minute BIGINT, PRIMARY KEY (source, symbol, minute))"
                    )
                )
                connection.execute(
                    text("INSERT INTO cvd_bucket VALUES ('kucoin_futures', 'A', 60)")
                )
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                migration.upgrade()
                assert {
                    c["name"] for c in inspect(connection).get_columns("cvd_bucket")
                } >= {"multiplier", "buy", "sell", "covered", "last_trade_ns"}
                if partially_migrated:
                    assert connection.execute(
                        text("SELECT buy, covered FROM cvd_bucket")
                    ).one() == (0, 0)
                migration.downgrade()
                migration.downgrade()
                assert not inspect(connection).has_table("cvd_minute")
        engine.dispose()


@pytest.mark.parametrize("schema", ["pre_migration", "partial", "migrated"])
def test_dropping_market_rollup_keeps_symbol_finalization_and_freshness(schema):
    previous = import_module("api.alembic.versions.c8d71b9e204f_add_cvd_buckets")
    migration = import_module(
        "api.alembic.versions.031e8a292d22_drop_cvd_minute_aggregate"
    )
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            previous.upgrade()
            connection.execute(
                text(
                    "INSERT INTO cvd_bucket (source, symbol, minute, buy, sell, multiplier) "
                    "VALUES ('kucoin_futures', 'SOLUSDTM', 60, 5, 1, 0.1), "
                    "('kucoin_futures', 'SOLUSDTM', 120, 2, 0, 0.1)"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO cvd_minute (source, minute, finalized, updated_at) "
                    "VALUES ('kucoin_futures', 60, 1, '2026-12-09 10:00:00+00:00')"
                )
            )
            if schema == "migrated":
                migration.upgrade()
            elif schema == "partial":
                # Columns exist, but the rollup was never copied or dropped.
                connection.execute(
                    text(
                        "ALTER TABLE cvd_bucket ADD COLUMN finalized BOOLEAN NOT NULL DEFAULT 0"
                    )
                )
                connection.execute(
                    text(
                        "ALTER TABLE cvd_bucket ADD COLUMN updated_at DATETIME NOT NULL "
                        "DEFAULT '1970-01-01 00:00:00+00:00'"
                    )
                )
            migration.upgrade()
            migration.upgrade()
            assert not inspect(connection).has_table("cvd_minute")
            rows = connection.execute(
                text(
                    "SELECT minute, finalized, updated_at FROM cvd_bucket ORDER BY minute"
                )
            ).all()
            # A minute with a rollup row keeps its state; one without stays stale.
            assert [tuple(row) for row in rows] == [
                (60, 1, "2026-12-09 10:00:00+00:00"),
                (120, 0, "1970-01-01 00:00:00+00:00"),
            ]
            migration.downgrade()
            migration.downgrade()
            assert inspect(connection).has_table("cvd_minute")
            assert {
                c["name"] for c in inspect(connection).get_columns("cvd_bucket")
            }.isdisjoint({"finalized", "updated_at"})
    engine.dispose()


def test_representative_execution_load_stays_bounded():
    flow = flow_at_start({f"S{i}": 0.001 for i in range(780)})
    started = perf_counter()
    for i in range(50_000):
        assert flow.trade(execution(symbol=f"S{i % 780}", trade_id=str(i)), START + 2)
    assert flow.trades == 50_000
    assert len(flow.snapshot(START + 2)) == 780
    # A generous budget detects accidental per-execution I/O or quadratic dedup.
    assert perf_counter() - started < 10
    flow.prune(START + 181)
    assert not flow.seen


@pytest.mark.skipif(
    __import__("os").getenv("CVD_TEST_POSTGRES_URL") is None,
    reason="isolated PostgreSQL URL required",
)
@pytest.mark.parametrize("saved_second", [1, 4])
def test_postgres_owner_snapshot_retry_and_restart(saved_second):

    engine = create_engine(os.environ["CVD_TEST_POSTGRES_URL"])
    getattr(CvdBucketTable, "__table__").create(engine, checkfirst=True)
    with engine.connect() as owner, engine.connect() as other:
        acquire_cvd_owner(owner)
        with pytest.raises(RuntimeError, match="Another"):
            acquire_cvd_owner(other)
        other.rollback()
        flow = flow_at_start()
        assert flow.trade(execution(second=saved_second), START + 1)
        snapshot = flow.snapshot(START + 1)
        save_cvd_checkpoint(owner, snapshot, START + 1)
        save_cvd_checkpoint(owner, snapshot, START + 1)
        restarted = Flow(flow.contracts, (START + 2) * 10**9)
        restore(owner, restarted)
        assert restarted.minutes[START].symbols["SOLUSDTM"].buy == pytest.approx(
            28.6952
        )
        assert not restarted.minutes[START].symbols["SOLUSDTM"].covered
        assert not restarted.trade(execution(second=saved_second), START + 3)
        assert restarted.trade(execution(trade_id="after", second=5), START + 5)
        save_cvd_checkpoint(owner, restarted.snapshot(START + 5), START + 5)
        assert owner.execute(
            text(
                "SELECT buy FROM cvd_bucket WHERE symbol='SOLUSDTM' AND minute=:minute"
            ),
            {"minute": START},
        ).scalar_one() == pytest.approx(57.3904)
        owner.rollback()
        owner.invalidate()
        acquire_cvd_owner(other)
        other.invalidate()
    engine.dispose()


def test_first_execution_in_new_minute_does_not_wait_for_checkpoint_tick():
    flow = flow_at_start()
    assert flow.trade(execution(second=60), START + 60)
    assert flow.minutes[START + 60].symbols["SOLUSDTM"].buy == pytest.approx(28.6952)


def test_plausible_exchange_clock_skew_can_cross_minute_boundary():
    flow = flow_at_start()
    assert flow.trade(execution(second=60), START + 58)
    assert flow.minutes[START + 60].symbols["SOLUSDTM"].buy == pytest.approx(28.6952)


@pytest.mark.asyncio
@pytest.mark.parametrize("trade_count", [1, 500])
async def test_websocket_ack_ping_and_reconnect_gap(monkeypatch, trade_count):
    import asyncio
    import json
    import time
    from websockets.asyncio.server import serve

    flow = Flow({"SOLUSDTM": 0.1}, time.time_ns())
    flow.tick(time.time())
    subscribed = asyncio.Event()
    received_ping = asyncio.Event()
    received_trades = asyncio.Event()
    connections = []

    def on_message(message, pending, symbols):
        handle_message(flow, message, pending, symbols)
        if flow.trades == trade_count:
            received_trades.set()

    async def exchange(ws):
        connections.append(ws)
        await ws.send(json.dumps({"type": "welcome"}))
        async for raw in ws:
            message = json.loads(raw)
            if message["type"] == "subscribe":
                assert message["topic"] == "/contractMarket/execution:SOLUSDTM"
                assert message["response"]
                await ws.send(json.dumps({"type": "ack", "id": message["id"]}))
                for index in range(trade_count):
                    await ws.send(
                        json.dumps(
                            {
                                "type": "message",
                                "subject": "match",
                                "topic": "/contractMarket/execution:SOLUSDTM",
                                "data": execution(trade_id=str(index + 1))
                                | {"ts": time.time_ns()},
                            }
                        )
                    )
                subscribed.set()
            elif message["type"] == "ping":
                received_ping.set()
                await ws.send(json.dumps({"type": "pong", "id": message["id"]}))

    async with serve(exchange, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(
            "cronjobs.cvd.kucoin_futures.public_request",
            lambda *args: {
                "token": "test",
                "instanceServers": [
                    {
                        "endpoint": f"ws://127.0.0.1:{port}",
                        "pingInterval": 100,
                        "pingTimeout": 1000,
                    }
                ],
            },
        )
        stop = asyncio.Event()
        task = asyncio.create_task(
            stream_executions(["SOLUSDTM"], stop, on_message, flow.disconnect)
        )
        try:
            await asyncio.wait_for(subscribed.wait(), 2)
            await asyncio.wait_for(received_ping.wait(), 2)
            await asyncio.wait_for(received_trades.wait(), 2)
            assert "SOLUSDTM" in flow.acknowledged
            assert flow.trades == flow.seen_count == trade_count
            assert sum(
                b.buy for m in flow.minutes.values() for b in m.symbols.values()
            ) == pytest.approx(28.6952 * trade_count)
            await connections[0].close()
            for _ in range(100):
                if "SOLUSDTM" not in flow.acknowledged:
                    break
                await asyncio.sleep(0.01)
            assert "SOLUSDTM" not in flow.acknowledged
            assert not any(row["covered"] for row in flow.snapshot(time.time()))
        finally:
            stop.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["ack", "pong"])
async def test_missing_ack_or_pong_invalidates_subscription(monkeypatch, missing):
    import asyncio
    import json
    import time
    from websockets.asyncio.server import serve

    flow = Flow({"SOLUSDTM": 0.1}, time.time_ns())
    flow.tick(time.time())
    closed = asyncio.Event()

    async def exchange(ws):
        await ws.send(json.dumps({"type": "welcome"}))
        try:
            async for raw in ws:
                message = json.loads(raw)
                if message["type"] == "subscribe" and missing != "ack":
                    await ws.send(json.dumps({"type": "ack", "id": message["id"]}))
                if message["type"] == "ping" and missing != "pong":
                    await ws.send(json.dumps({"type": "pong", "id": message["id"]}))
        finally:
            closed.set()

    async with serve(exchange, "127.0.0.1", 0) as server:
        monkeypatch.setattr("cronjobs.cvd.kucoin_futures.ACK_TIMEOUT", 0.1)
        monkeypatch.setattr(
            "cronjobs.cvd.kucoin_futures.public_request",
            lambda *args: {
                "token": "test",
                "instanceServers": [
                    {
                        "endpoint": f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}",
                        "pingInterval": 100,
                        "pingTimeout": 100,
                    }
                ],
            },
        )
        stop = asyncio.Event()
        task = asyncio.create_task(
            stream_executions(
                ["SOLUSDTM"], stop, partial(handle_message, flow), flow.disconnect
            )
        )
        try:
            await asyncio.wait_for(closed.wait(), 3)
            await asyncio.sleep(0.01)
            assert not flow.acknowledged
            assert not any(row["covered"] for row in flow.snapshot(time.time()))
        finally:
            stop.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def save_symbol_minute(
    session,
    minute,
    *,
    symbol="SOLUSDTM",
    source=KUCOIN_SOURCE,
    buy=0,
    sell=0,
    covered=True,
    finalized=True,
    multiplier=0.1,
    updated_at=None,
):
    session.add(
        CvdBucketTable(
            source=source,
            symbol=symbol,
            minute=minute,
            buy=buy,
            sell=sell,
            covered=covered,
            multiplier=multiplier,
            finalized=finalized,
            updated_at=datetime.fromtimestamp(
                updated_at if updated_at is not None else minute, timezone.utc
            ),
        )
    )
    session.commit()


def test_symbol_cvd_uses_own_notional_coverage_and_multiplier_history(cvd_engine):
    now = START + 5 * 60 + 20
    with Session(cvd_engine) as session:
        save_symbol_minute(session, START - 60, buy=999)
        save_symbol_minute(session, START, buy=100, sell=20)
        # A quiet covered market stays complete.
        save_symbol_minute(session, START + 60)
        save_symbol_minute(session, START + 180, buy=7, sell=10, covered=False)
        save_symbol_minute(
            session, START + 240, buy=20, multiplier=0.2, finalized=False
        )
        save_symbol_minute(
            session,
            START + 300,
            buy=1,
            sell=2,
            multiplier=0.2,
            finalized=False,
            updated_at=now,
        )
        save_symbol_minute(session, START, symbol="OTHERUSDTM", buy=999)
        save_symbol_minute(session, START, source="other_exchange", buy=999)
        result = query_cvd_symbol(session, "SOLUSDTM", 6, now)
    first, quiet, missing, disconnected, mutable, current = result["data"]
    assert first["buy"] == 100 and first["sell"] == 20 and first["cvd"] == 80
    assert first["complete"] and first["expected_symbols"] == 1
    assert quiet["cvd"] == 80 and quiet["buy"] == quiet["sell"] == 0
    assert quiet["complete"] and not quiet["universe_changed"]
    assert missing["gap"] and missing["cvd"] is None
    assert missing["buy"] is None and missing["observed_minutes"] == 0
    assert disconnected["cvd"] == 77 and disconnected["covered_symbols"] == 0
    assert disconnected["gap"]
    assert mutable["cvd"] == 97 and mutable["universe_changed"] and mutable["gap"]
    assert current["cvd"] == 96 and current["current"] and current["gap"]
    assert not current["universe_changed"]
    assert result["reset_at"].timestamp() == START
    assert result["source"] == KUCOIN_SOURCE and result["symbol"] == "SOLUSDTM"
    assert result["partial"] and not result["stale"]


def test_symbol_freshness_does_not_follow_other_markets(cvd_engine):
    with Session(cvd_engine) as session:
        save_symbol_minute(session, START, buy=12, updated_at=START)
        save_symbol_minute(
            session, START + 180, symbol="OTHERUSDTM", updated_at=START + 180
        )
        result = query_cvd_symbol(session, "SOLUSDTM", 4, START + 180)
        assert result["stale"] and result["updated_at"].timestamp() == START
        assert result["data"][0]["cvd"] == 12
        assert result["data"][-1]["cvd"] is None
        # A delisted symbol still has readable history, until retention removes it.
        empty = query_cvd_symbol(session, "UNKNOWN", 4, START + 180)
        assert empty["data"] == [] and empty["stale"] and empty["updated_at"] is None
        # A selected window with only finalized quiet observations is complete.
        quiet = query_cvd_symbol(session, "SOLUSDTM", 1, START)
        assert not quiet["partial"]


def test_symbol_api_validates_bounds_normalizes_symbol_and_returns_saved_data(
    cvd_engine,
):
    app = FastAPI()
    app.include_router(charts_blueprint, prefix="/charts")

    def session():
        with Session(cvd_engine) as db:
            yield db

    app.dependency_overrides[get_session] = session
    with Session(cvd_engine) as db:
        save_symbol_minute(db, START, buy=123.456789, sell=23.0, finalized=False)
    client = TestClient(app)
    with patch("api.charts.routes.time", return_value=START) as clock:
        for suffix in (
            "",
            "symbol=",
            "symbol=SOL/USDTM",
            "symbol=" + "A" * 65,
            "symbol=SOLUSDTM&limit=0",
            "symbol=SOLUSDTM&limit=10081",
            "symbol=SOLUSDTM&limit=bad",
        ):
            assert client.get("/charts/cvd-symbol?" + suffix).status_code == 422
        assert clock.call_count == 0
        response = client.get("/charts/cvd-symbol?symbol=solusdtm&limit=1")
        assert response.status_code == 200
        result = response.json()
        assert result["symbol"] == "SOLUSDTM" and not result["stale"]
        assert result["data"][0]["cvd"] == pytest.approx(100.456789)
        assert result["data"][0]["current"] and result["data"][0]["gap"]
        assert (
            len(client.get("/charts/cvd-symbol?symbol=SOLUSDTM").json()["data"]) == 15
        )
        assert (
            len(
                client.get("/charts/cvd-symbol?symbol=SOLUSDTM&limit=10080").json()[
                    "data"
                ]
            )
            == 10080
        )
        assert client.get("/charts/cvd-symbol?symbol=UNKNOWNUSDTM").json()["data"] == []


@pytest.mark.parametrize(
    "query",
    [
        "symbol=SOLUSDT",
        "symbol=SOL-USDT",
        "symbol=SOLUSDTM&market_type=SPOT",
        "symbol=SOLUSDTM&market_type=MARGIN",
    ],
)
def test_symbol_cvd_reports_data_unavailable_for_unsupported_markets(cvd_engine, query):
    app = FastAPI()
    app.include_router(charts_blueprint, prefix="/charts")

    def session():
        with Session(cvd_engine) as db:
            yield db

    app.dependency_overrides[get_session] = session
    with Session(cvd_engine) as db:
        save_symbol_minute(db, START, buy=123, sell=23)
    client = TestClient(app)

    response = client.get("/charts/cvd-symbol?" + query)

    assert response.status_code == 404
    assert (
        response.json()["detail"]
        == "CVD data not available: only KuCoin USDTM and Hyperliquid USDCM futures are supported"
    )


def test_an_exchange_without_cvd_waits_quietly_instead_of_failing(monkeypatch, caplog):
    stop = asyncio.Event()
    attempts = []

    async def unavailable(_stop):
        attempts.append(1)
        if len(attempts) == 3:
            stop.set()
        raise NotImplementedError("CVD collection is not implemented for hyperliquid")

    monkeypatch.setattr(collector, "run", unavailable)
    monkeypatch.setattr(collector, "UNAVAILABLE_RECHECK_SECONDS", 0.01)

    with caplog.at_level("INFO"):
        asyncio.run(collector.supervise_cvd(stop))

    assert len(attempts) == 3
    messages = [record for record in caplog.records if "CVD" in record.message]
    assert [record.levelname for record in messages] == ["INFO"]


def test_an_exchange_switch_saves_the_trades_since_the_last_checkpoint(monkeypatch):
    clock = [START - 899]
    flows: list[Flow] = []
    stop = asyncio.Event()
    saved: list[list[dict]] = []

    @asynccontextmanager
    async def owner_connection():
        yield SimpleNamespace(invalidated=False)

    def load_contracts():
        if not saved:
            return Universe(KUCOIN_SOURCE, {"SOLUSDTM": 0.1})
        # A trade that arrives after the last checkpoint, then the switch.
        assert flows[0].trade(execution(second=2), START + 3)
        return Universe(HYPERLIQUID_SOURCE, {"XBTUSDCM": 1.0}, {"XBTUSDCM": "BTC"})

    def save_checkpoint(_connection, snapshot, _now):
        saved.append(snapshot)
        clock[0] = START + 3
        # Fail, rather than loop forever, if the run does not end.
        if len(saved) > 5:
            stop.set()

    async def stream_executions(_symbols, _stop, on_message, _on_disconnect):
        flows.append(on_message.args[0])
        await asyncio.Event().wait()

    monkeypatch.setattr(collector, "owner_connection", owner_connection)
    monkeypatch.setattr(collector, "load_contracts", load_contracts)
    monkeypatch.setattr(collector, "restore", lambda _connection, _flow: None)
    monkeypatch.setattr(collector, "save_cvd_checkpoint", save_checkpoint)
    monkeypatch.setattr(collector, "stream_executions", stream_executions)
    monkeypatch.setattr(collector, "CHECKPOINT_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(
        collector,
        "time",
        SimpleNamespace(
            time=lambda: clock[0], time_ns=lambda: int(clock[0] * 1_000_000_000)
        ),
    )

    asyncio.run(collector.run(stop))

    assert len(saved) == 2
    assert not any(row["buy"] or row["sell"] for row in saved[0])
    assert any(row["buy"] or row["sell"] for row in saved[1])


def hyperliquid_trade(tid: int, second: int, side: str = "B", coin: str = "kPEPE"):
    return {
        "coin": coin,
        "side": side,
        "px": "0.0039",
        "sz": "1000.5",
        "time": (START + second) * 1000,
        "tid": tid,
    }


def test_hyperliquid_trades_count_coins_and_skip_the_replayed_history(monkeypatch):
    symbol = "1000PEPEUSDCM"
    flow = Flow({symbol: 1.0}, START * 1_000_000_000, HYPERLIQUID_SOURCE)
    pending = {"kPEPE": (symbol, 0.0)}
    monkeypatch.setattr("cronjobs.cvd.hyperliquid.time.time", lambda: START + 70)
    handle = partial(handle_trades, flow, {"kPEPE": symbol})

    handle(
        {
            "channel": "subscriptionResponse",
            "data": {"subscription": {"type": "trades", "coin": "kPEPE"}},
        },
        pending,
        [symbol],
    )
    # The first message replays trades from before the collector started.
    handle(
        {
            "channel": "trades",
            "data": [
                hyperliquid_trade(1, -30),
                hyperliquid_trade(2, 61),
                hyperliquid_trade(3, 62, side="A"),
                hyperliquid_trade(2, 61),
            ],
        },
        pending,
        [symbol],
    )

    assert not pending and symbol in flow.acknowledged
    assert flow.rejected == 0
    bucket = flow.minutes[START + 60].symbols[symbol]
    # Fractional sizes, one trade each way, and the repeated trade once.
    assert bucket.buy == pytest.approx(0.0039 * 1000.5)
    assert bucket.sell == pytest.approx(0.0039 * 1000.5)
    assert {row["source"] for row in flow.snapshot(START + 70)} == {HYPERLIQUID_SOURCE}


def test_a_refused_hyperliquid_subscription_restarts_the_connection():
    flow = Flow({"XBTUSDCM": 1.0}, START * 1_000_000_000, HYPERLIQUID_SOURCE)

    with pytest.raises(ValueError, match="rejected"):
        handle_trades(
            flow, {}, {"channel": "error", "data": "Invalid subscription"}, {}, []
        )


def test_cvd_collects_the_listed_hyperliquid_perps_by_binbot_id(monkeypatch):
    settings = AutotradeTable(exchange_id=ExchangeId.HYPERLIQUID, fiat="USDC")
    monkeypatch.setattr(
        "cronjobs.cvd.contracts.AutotradeCrud.get_settings", lambda self: settings
    )
    with (
        patch("cronjobs.cvd.contracts.engine") as engine,
        patch("cronjobs.cvd.contracts.HyperliquidFuturesPublic") as market,
    ):
        connection = engine.connect.return_value.__enter__.return_value
        connection.execute.return_value = [
            ("XBTUSDCM", "BTC"),
            ("GONEUSDCM", "GONE"),
        ]
        market.return_value.get_asset_contexts.side_effect = lambda dex: (
            {"BTC": {}} if dex == "" else {}
        )

        universe = load_contracts()

    assert universe == Universe(
        HYPERLIQUID_SOURCE, {"XBTUSDCM": 1.0}, {"XBTUSDCM": "BTC"}
    )


def test_hyperliquid_symbols_read_their_own_feed(cvd_engine):
    flow = Flow({"XBTUSDCM": 1.0}, START * 1_000_000_000, HYPERLIQUID_SOURCE)
    flow.acknowledged = {"XBTUSDCM": START - 1}
    assert flow.trade(execution(symbol="XBTUSDCM"), START + 2)
    with Session(cvd_engine) as session:
        session.add_all(CvdBucketTable(**row) for row in flow.snapshot(START + 2))
        session.commit()

        result = query_cvd_symbol(session, "XBTUSDCM", 1, START + 2)

    assert result["source"] == HYPERLIQUID_SOURCE
    assert result["data"][0]["buy"] == pytest.approx(4 * 71.738)


def test_a_silent_hyperliquid_socket_leaves_the_minute_it_went_quiet_partial(
    monkeypatch,
):
    """The silence is noticed a minute late, after that minute has closed."""
    clock = [START]
    stop = asyncio.Event()
    flow = Flow({"XBTUSDCM": 1.0}, START * 1_000_000_000, HYPERLIQUID_SOURCE)
    flow.acknowledged = {"XBTUSDCM": START - 1}
    flow.tick(START)

    class SilentSocket:
        messages = 0

        async def send(self, _message):
            pass

        async def recv(self):
            self.messages += 1
            if self.messages == 1:
                clock[0] = START + 40
                return '{"channel": "pong"}'
            # Nothing more arrives until the receive timeout.
            # The collector keeps ticking while the socket is silent.
            for second in range(START, START + 101, 5):
                flow.tick(second)
            clock[0] = START + 100
            stop.set()
            raise TimeoutError

    @asynccontextmanager
    async def connect(*_args, **_kwargs):
        yield SilentSocket()

    monkeypatch.setattr("cronjobs.cvd.hyperliquid.connect", connect)
    monkeypatch.setattr(
        "cronjobs.cvd.hyperliquid.time",
        SimpleNamespace(time=lambda: clock[0], monotonic=perf_counter),
    )

    asyncio.run(
        stream_trades(
            ["XBTUSDCM"],
            stop,
            partial(handle_trades, flow, {"BTC": "XBTUSDCM"}),
            flow.disconnect,
            names={"XBTUSDCM": "BTC"},
        )
    )

    rows = {row["minute"]: row for row in flow.snapshot(START + 300)}
    assert rows[START]["finalized"]
    assert not rows[START]["covered"]


def test_a_disconnect_just_after_a_message_still_looks_back_thirty_seconds(
    monkeypatch,
):
    """A pong after the minute rolls over says nothing about its late trades."""
    clock = [START]
    stop = asyncio.Event()
    flow = Flow({"XBTUSDCM": 1.0}, START * 1_000_000_000, HYPERLIQUID_SOURCE)
    flow.acknowledged = {"XBTUSDCM": START - 1}
    flow.tick(START)

    class DroppedSocket:
        messages = 0

        async def send(self, _message):
            pass

        async def recv(self):
            self.messages += 1
            if self.messages == 1:
                for second in range(START, START + 69, 5):
                    flow.tick(second)
                clock[0] = START + 68
                return '{"channel": "pong"}'
            clock[0] = START + 70
            stop.set()
            raise ConnectionError("closed")

    @asynccontextmanager
    async def connect(*_args, **_kwargs):
        yield DroppedSocket()

    monkeypatch.setattr("cronjobs.cvd.hyperliquid.connect", connect)
    monkeypatch.setattr(
        "cronjobs.cvd.hyperliquid.time",
        SimpleNamespace(time=lambda: clock[0], monotonic=perf_counter),
    )

    asyncio.run(
        stream_trades(
            ["XBTUSDCM"],
            stop,
            partial(handle_trades, flow, {"BTC": "XBTUSDCM"}),
            flow.disconnect,
            names={"XBTUSDCM": "BTC"},
        )
    )

    rows = {row["minute"]: row for row in flow.snapshot(START + 300)}
    assert not rows[START]["covered"]
