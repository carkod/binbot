"""What KuCoin receives from the grid ladder flows.

Each flow runs the real grid lifecycle against a real pybinbot KucoinFutures
whose SDK services are faked (see kucoin_sdk_harness). The expected requests
and ladder state were recorded from the grid code before it moved onto the
exchange-neutral protocol. They must not change: a different request here is
a behaviour change on KuCoin, not a refactor.
"""

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pybinbot import ExchangeId, GridLadderStatus
from sqlalchemy import Engine
from sqlmodel import Session, delete

from api.databases.crud.grid_ladder_crud import GridLadderCrud
from api.databases.tables.grid_ladder_table import (
    GridLadderTable,
    GridLevelTable,
    GridOrderTable,
)
from api.databases.tables.signals_table import SignalsTable
from api.databases.tables.symbol_table import SymbolTable
from api.grid_ladders.lifecycle import GridLadderLifecycle
from api.grid_ladders.routes import (
    GridContractMeta,
    _fetch_kucoin_futures_contract_meta,
)
from tests.kucoin_sdk_harness import NOW_MS, FakeKucoinSdk, kucoin_client

SYMBOL = "ADAUSDC"
FUTURES_SYMBOL = "ADAUSDCM"


@pytest.fixture(autouse=True)
def clean_grid_tables(create_test_tables: Engine) -> Iterator[None]:
    def clean() -> None:
        with Session(create_test_tables) as session:
            session.exec(delete(GridOrderTable))
            session.exec(delete(GridLevelTable))
            session.exec(delete(GridLadderTable))
            session.exec(delete(SignalsTable))
            session.commit()

    clean()
    yield
    clean()


@pytest.fixture(autouse=True)
def frozen_exchange(monkeypatch: pytest.MonkeyPatch) -> None:
    """No order wait, a book as fresh as the fake's timestamp, and the
    balance and contract rules the ladder is sized from."""
    monkeypatch.setattr("pybinbot.apis.kucoin.futures.sleep", lambda seconds: None)
    monkeypatch.setattr(
        "api.deals.futures.liquidity.time_ns",
        lambda: NOW_MS * 1_000_000,
    )
    balance = SimpleNamespace(fiat_available=10_000)

    class Accounts:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def get_balance(self) -> SimpleNamespace:
            return balance

    monkeypatch.setattr("api.grid_ladders.routes.ConsolidatedAccounts", Accounts)
    monkeypatch.setattr(
        "api.grid_ladders.base_lifecycle.ConsolidatedAccounts", Accounts
    )
    monkeypatch.setattr(
        "api.grid_ladders.routes._fetch_kucoin_futures_contract_meta",
        lambda symbol_row: GridContractMeta(
            multiplier=1, lot_size=1, qty_precision=0, taker_fee_rate=0, min_notional=0
        ),
    )


@pytest.fixture()
def session(create_test_tables: Engine) -> Iterator[Session]:
    with Session(create_test_tables) as session:
        yield session


@pytest.fixture()
def sdk() -> FakeKucoinSdk:
    return FakeKucoinSdk()


@pytest.fixture()
def grid(sdk: FakeKucoinSdk, session: Session) -> GridLadderLifecycle:
    return GridLadderLifecycle(
        cast(
            Any,
            SimpleNamespace(futures_api=kucoin_client(sdk), exchange=ExchangeId.KUCOIN),
        ),
        session,
    )


@pytest.fixture()
def ladder_id(client: TestClient, grid: GridLadderLifecycle) -> UUID:
    """A five-level ladder (buys at 90 and 95, sells at 105 and 110, two
    contracts each) whose entries are already resting on KuCoin."""
    payload = {
        "symbol": SYMBOL,
        "fiat": "USDC",
        "exchange": "kucoin",
        "algorithm_name": "fixed_grid",
        "range_low": 90,
        "range_high": 110,
        "level_count": 5,
        "total_margin": 1000,
        "breakout_low": 85,
        "breakout_high": 115,
        "context": {"market_regime": "RANGE"},
    }
    response = client.post("/grid-ladders", json=payload)
    assert response.status_code == 200, response.json()
    grid.process_symbol(SYMBOL)
    return UUID(response.json()["detail"]["id"])


def fill(sdk: FakeKucoinSdk, order_id: str, quantity: float | None = None) -> None:
    """KuCoin fills a resting order at its limit price: all of it by
    default, which finishes it."""
    order = sdk.orders[order_id]
    size = float(order["size"])
    sdk._fill(order, size if quantity is None else quantity, float(order["price"]))
    if float(order["filledSize"]) >= size:
        order.update(status="done", isActive=False, endAt=NOW_MS)


def ladder_state(session: Session, ladder_id: UUID) -> dict[str, Any]:
    session.expire_all()
    ladder = GridLadderCrud(session).get(ladder_id)
    assert ladder is not None
    context = ladder.context or {}
    return {
        "status": str(getattr(ladder.status, "value", ladder.status)),
        "close_reason": context.get("close_reason"),
        "realized_pnl": ladder.realized_pnl,
        "used_margin": ladder.used_margin,
        "levels": sorted(
            (
                level.level_index,
                level.side,
                level.status,
                level.contracts,
                level.filled_entry_qty,
                level.entry_order_id,
                level.take_profit_order_id,
                level.realized_pnl,
            )
            for level in ladder.levels
        ),
        "orders": sorted(
            (
                order.exchange_order_id,
                order.order_role,
                order.side,
                order.status,
                order.price,
                order.contracts,
                order.filled_qty,
                order.filled_price,
            )
            for order in ladder.orders
        ),
    }


def resting_id(session: Session, ladder_id: UUID, role: str) -> str:
    ladder = GridLadderCrud(session).get(ladder_id)
    assert ladder is not None
    return next(
        order.exchange_order_id
        for order in ladder.orders
        if order.order_role == role and order.status == "NEW"
    )


# ---- what KuCoin receives ---------------------------------------------------

MARGIN_MODE = (
    "switch_margin_mode",
    {"symbol": FUTURES_SYMBOL, "marginMode": "ISOLATED"},
)
CANCEL_ALL = ("cancel_all_orders_v3", {"symbol": FUTURES_SYMBOL})


def add_order(
    oid: str, side: str, order_type: str, size: int, reduce_only: bool, **fields: Any
) -> tuple[str, dict[str, Any]]:
    """An add_order body as KuCoin receives it, with the SDK's defaults."""
    body: dict[str, Any] = {
        "clientOid": oid,
        "side": side,
        "symbol": FUTURES_SYMBOL,
        "leverage": 1,
        "type": order_type,
        "reduceOnly": reduce_only,
        "closeOrder": False,
        "forceHold": False,
        "marginMode": "ISOLATED",
        "size": size,
        "timeInForce": "GTC",
        "postOnly": False,
        "hidden": False,
        "iceberg": False,
    }
    body.update(fields)
    return ("add_order", body)


def entry(oid: str, side: str, price: str) -> tuple[str, dict[str, Any]]:
    return add_order(oid, side, "limit", 2, False, price=price)


def protective_stop(oid: str, size: int) -> tuple[str, dict[str, Any]]:
    """Reduce-only stop-market sell at the ladder's breakout low."""
    return add_order(
        oid,
        "sell",
        "market",
        size,
        True,
        stop="down",
        stopPriceType="TP",
        stopPrice="85.0",
    )


def take_profit(oid: str) -> tuple[str, dict[str, Any]]:
    return add_order(oid, "sell", "limit", 2, True, price="100.0")


def market_close(oid: str) -> tuple[str, dict[str, Any]]:
    return add_order(oid, "sell", "market", 2, True)


def cancel(order_id: str) -> tuple[str, dict[str, Any]]:
    return ("cancel_order_by_id", {"orderId": order_id})


def cancel_stops(*order_ids: str) -> tuple[str, dict[str, Any]]:
    return ("batch_cancel_orders", {"orderIdsList": list(order_ids)})


# ---- ladder state -------------------------------------------------------------

RESTING_ENTRIES = [
    ("kc-1", "entry", "buy", "NEW", 90.0, 2, 0.0, None),
    ("kc-2", "entry", "buy", "NEW", 95.0, 2, 0.0, None),
    ("kc-3", "entry", "sell", "NEW", 105.0, 2, 0.0, None),
    ("kc-4", "entry", "sell", "NEW", 110.0, 2, 0.0, None),
]
NEUTRAL = (2, "neutral", "pending", 0, 0.0, None, None, 0.0)
NEUTRAL_CANCELLED = (2, "neutral", "cancelled", 0, 0.0, None, None, 0.0)
FILLED_BUY_95 = ("kc-2", "entry", "buy", "FILLED", 95.0, 2, 2.0, 95.0)
CANCELLED_SELLS = [
    ("kc-3", "entry", "sell", "CANCELED", 105.0, 2, 0.0, None),
    ("kc-4", "entry", "sell", "CANCELED", 110.0, 2, 0.0, None),
]
PAUSED_SELL_LEVELS = [
    (3, "sell", "pending", 2, 0.0, "kc-3", None, 0.0),
    (4, "sell", "pending", 2, 0.0, "kc-4", None, 0.0),
]
CANCELLED_LEVELS_AFTER_FILLED_BUY = [
    (0, "buy", "cancelled", 2, 0.0, "kc-1", None, 0.0),
    (1, "buy", "cancelled", 2, 2.0, "kc-2", "kc-6", 0.0),
    NEUTRAL_CANCELLED,
    (3, "sell", "cancelled", 2, 0.0, "kc-3", None, 0.0),
    (4, "sell", "cancelled", 2, 0.0, "kc-4", None, 0.0),
]
CANCELLED_UNFILLED_LADDER = {
    "levels": [
        (0, "buy", "cancelled", 2, 0.0, "kc-1", None, 0.0),
        (1, "buy", "cancelled", 2, 0.0, "kc-2", None, 0.0),
        NEUTRAL_CANCELLED,
        (3, "sell", "cancelled", 2, 0.0, "kc-3", None, 0.0),
        (4, "sell", "cancelled", 2, 0.0, "kc-4", None, 0.0),
    ],
    "orders": [
        ("kc-1", "entry", "buy", "CANCELED", 90.0, 2, 0.0, None),
        ("kc-2", "entry", "buy", "CANCELED", 95.0, 2, 0.0, None),
        *CANCELLED_SELLS,
    ],
}


def protected_buy(sdk: FakeKucoinSdk, grid: GridLadderLifecycle) -> None:
    """The 95 buy filled: the sells are cancelled and the level has a stop
    (kc-5) and a take profit (kc-6) resting."""
    fill(sdk, "kc-2")
    grid.process_symbol(SYMBOL)
    sdk.requests.clear()


def test_places_the_ladder_entries(
    sdk: FakeKucoinSdk, session: Session, ladder_id: UUID
) -> None:
    assert sdk.writes() == [
        MARGIN_MODE,
        entry("oid-1", "buy", "90.0"),
        MARGIN_MODE,
        entry("oid-2", "buy", "95.0"),
        MARGIN_MODE,
        entry("oid-3", "sell", "105.0"),
        MARGIN_MODE,
        entry("oid-4", "sell", "110.0"),
    ]
    assert ladder_state(session, ladder_id) == {
        "status": "active",
        "close_reason": None,
        "realized_pnl": 0.0,
        "used_margin": 0.0,
        "levels": [
            (0, "buy", "open", 2, 0.0, "kc-1", None, 0.0),
            (1, "buy", "open", 2, 0.0, "kc-2", None, 0.0),
            NEUTRAL,
            (3, "sell", "open", 2, 0.0, "kc-3", None, 0.0),
            (4, "sell", "open", 2, 0.0, "kc-4", None, 0.0),
        ],
        "orders": RESTING_ENTRIES,
    }


def test_entry_fill_cancels_the_other_side_and_protects_the_level(
    sdk: FakeKucoinSdk,
    session: Session,
    grid: GridLadderLifecycle,
    ladder_id: UUID,
) -> None:
    fill(sdk, "kc-2")
    sdk.requests.clear()

    grid.process_symbol(SYMBOL)

    assert sdk.writes() == [
        cancel("kc-3"),
        cancel("kc-4"),
        MARGIN_MODE,
        protective_stop("oid-1", 2),
        MARGIN_MODE,
        take_profit("oid-2"),
    ]
    assert ladder_state(session, ladder_id) == {
        "status": "active",
        "close_reason": None,
        "realized_pnl": 0.0,
        "used_margin": 190.0,
        "levels": [
            (0, "buy", "open", 2, 0.0, "kc-1", None, 0.0),
            (1, "buy", "take_profit_open", 2, 2.0, "kc-2", "kc-6", 0.0),
            NEUTRAL,
            *PAUSED_SELL_LEVELS,
        ],
        "orders": [
            RESTING_ENTRIES[0],
            FILLED_BUY_95,
            *CANCELLED_SELLS,
            ("kc-5", "stop_loss", "sell", "NEW", 85.0, 2, 0.0, None),
            ("kc-6", "take_profit", "sell", "NEW", 100.0, 2, 0.0, None),
        ],
    }


def test_take_profit_fill_cancels_the_stop_and_rearms_both_sides(
    sdk: FakeKucoinSdk,
    session: Session,
    grid: GridLadderLifecycle,
    ladder_id: UUID,
) -> None:
    protected_buy(sdk, grid)
    fill(sdk, "kc-6")
    sdk.requests.clear()

    grid.process_symbol(SYMBOL)

    assert sdk.writes() == [
        cancel_stops("kc-5"),
        MARGIN_MODE,
        entry("oid-1", "buy", "95.0"),
        MARGIN_MODE,
        entry("oid-2", "sell", "105.0"),
        MARGIN_MODE,
        entry("oid-3", "sell", "110.0"),
    ]
    # 2 * (100 - 95) less the maker fee on both legs (0.0002).
    assert ladder_state(session, ladder_id) == {
        "status": "active",
        "close_reason": None,
        "realized_pnl": 9.922,
        "used_margin": 0.0,
        "levels": [
            (0, "buy", "open", 2, 0.0, "kc-1", None, 0.0),
            (1, "buy", "open", 2, 0.0, "kc-7", None, 9.922),
            NEUTRAL,
            (3, "sell", "open", 2, 0.0, "kc-8", None, 0.0),
            (4, "sell", "open", 2, 0.0, "kc-9", None, 0.0),
        ],
        "orders": [
            RESTING_ENTRIES[0],
            FILLED_BUY_95,
            *CANCELLED_SELLS,
            ("kc-5", "stop_loss", "sell", "CANCELED", 85.0, 2, 0.0, None),
            ("kc-6", "take_profit", "sell", "FILLED", 100.0, 2, 2.0, 100.0),
            ("kc-7", "entry", "buy", "NEW", 95.0, 2, 0.0, None),
            ("kc-8", "entry", "sell", "NEW", 105.0, 2, 0.0, None),
            ("kc-9", "entry", "sell", "NEW", 110.0, 2, 0.0, None),
        ],
    }


def test_a_partial_then_full_entry_fill_resizes_the_stop(
    sdk: FakeKucoinSdk,
    session: Session,
    grid: GridLadderLifecycle,
    ladder_id: UUID,
) -> None:
    fill(sdk, "kc-2", quantity=1)
    sdk.requests.clear()

    grid.process_symbol(SYMBOL)

    assert sdk.writes() == [
        MARGIN_MODE,
        protective_stop("oid-1", 1),
        cancel("kc-3"),
        cancel("kc-4"),
    ]
    assert ladder_state(session, ladder_id) == {
        "status": "active",
        "close_reason": None,
        "realized_pnl": 0.0,
        "used_margin": 95.0,
        "levels": [
            (0, "buy", "open", 2, 0.0, "kc-1", None, 0.0),
            (1, "buy", "open", 2, 1.0, "kc-2", None, 0.0),
            NEUTRAL,
            *PAUSED_SELL_LEVELS,
        ],
        "orders": [
            RESTING_ENTRIES[0],
            ("kc-2", "entry", "buy", "NEW", 95.0, 2, 1.0, 95.0),
            *CANCELLED_SELLS,
            ("kc-5", "stop_loss", "sell", "NEW", 85.0, 1, 0.0, None),
        ],
    }

    fill(sdk, "kc-2", quantity=1)
    sdk.requests.clear()

    grid.process_symbol(SYMBOL)

    assert sdk.writes() == [
        cancel_stops("kc-5"),
        MARGIN_MODE,
        protective_stop("oid-1", 2),
        MARGIN_MODE,
        take_profit("oid-2"),
    ]
    assert ladder_state(session, ladder_id) == {
        "status": "active",
        "close_reason": None,
        "realized_pnl": 0.0,
        "used_margin": 190.0,
        "levels": [
            (0, "buy", "open", 2, 0.0, "kc-1", None, 0.0),
            (1, "buy", "take_profit_open", 2, 2.0, "kc-2", "kc-7", 0.0),
            NEUTRAL,
            *PAUSED_SELL_LEVELS,
        ],
        "orders": [
            RESTING_ENTRIES[0],
            FILLED_BUY_95,
            *CANCELLED_SELLS,
            ("kc-5", "stop_loss", "sell", "CANCELED", 85.0, 1, 0.0, None),
            ("kc-6", "stop_loss", "sell", "NEW", 85.0, 2, 0.0, None),
            ("kc-7", "take_profit", "sell", "NEW", 100.0, 2, 0.0, None),
        ],
    }


def closed_after_filled_buy(
    close_reason: str, realized_pnl: float, stop: tuple[Any, ...]
) -> dict[str, Any]:
    return {
        "status": "closed",
        "close_reason": close_reason,
        "realized_pnl": realized_pnl,
        "used_margin": 0.0,
        "levels": CANCELLED_LEVELS_AFTER_FILLED_BUY,
        "orders": [
            ("kc-1", "entry", "buy", "CANCELED", 90.0, 2, 0.0, None),
            FILLED_BUY_95,
            *CANCELLED_SELLS,
            stop,
            ("kc-6", "take_profit", "sell", "CANCELED", 100.0, 2, 0.0, None),
        ],
    }


CANCELLED_STOP = ("kc-5", "stop_loss", "sell", "CANCELED", 85.0, 2, 0.0, None)


def test_a_range_break_with_exposure_closes_at_market(
    sdk: FakeKucoinSdk,
    session: Session,
    grid: GridLadderLifecycle,
    ladder_id: UUID,
) -> None:
    protected_buy(sdk, grid)
    sdk.price = 84

    grid.process_symbol(SYMBOL)

    assert sdk.writes() == [
        CANCEL_ALL,
        cancel_stops("kc-5"),
        MARGIN_MODE,
        market_close("oid-1"),
    ]
    # 2 * (84 - 95), a maker entry fee and a taker exit fee (0.0006).
    assert ladder_state(session, ladder_id) == closed_after_filled_buy(
        "range_break_down", -22.1388, CANCELLED_STOP
    )


def test_a_filled_protective_stop_closes_without_a_market_order(
    sdk: FakeKucoinSdk,
    session: Session,
    grid: GridLadderLifecycle,
    ladder_id: UUID,
) -> None:
    protected_buy(sdk, grid)
    sdk.trigger_stop("kc-5")
    sdk.requests.clear()

    grid.process_symbol(SYMBOL)

    assert sdk.writes() == [CANCEL_ALL]
    # Closed at the stop's trigger price, 85.
    assert ladder_state(session, ladder_id) == closed_after_filled_buy(
        "protective_stop_filled",
        -20.14,
        ("kc-5", "stop_loss", "sell", "FILLED", 85.0, 2, 2.0, 85.0),
    )


def test_a_missing_stop_with_exposure_recovers_by_flattening(
    sdk: FakeKucoinSdk,
    session: Session,
    grid: GridLadderLifecycle,
    ladder_id: UUID,
) -> None:
    protected_buy(sdk, grid)
    # Someone cancelled the stop on KuCoin; the position is still open.
    sdk.stop_ids.clear()

    grid.process_symbol(SYMBOL)

    assert sdk.writes() == [CANCEL_ALL, MARGIN_MODE, market_close("oid-1")]
    assert ladder_state(session, ladder_id) == closed_after_filled_buy(
        "error_recovery", 9.842, CANCELLED_STOP
    )


def test_a_manual_close_flattens_the_position(
    client: TestClient,
    sdk: FakeKucoinSdk,
    session: Session,
    grid: GridLadderLifecycle,
    ladder_id: UUID,
) -> None:
    protected_buy(sdk, grid)
    closed = client.post(
        f"/grid-ladders/{ladder_id}/close", json={"reason": "manual_close"}
    )
    assert closed.status_code == 200

    grid.process_symbol(SYMBOL)

    assert sdk.writes() == [
        CANCEL_ALL,
        cancel_stops("kc-5"),
        MARGIN_MODE,
        market_close("oid-1"),
    ]
    # Closed at market, 100.
    assert ladder_state(session, ladder_id) == closed_after_filled_buy(
        "manual_close", 9.842, CANCELLED_STOP
    )


def test_an_unfilled_range_break_only_cancels_the_entries(
    sdk: FakeKucoinSdk,
    session: Session,
    grid: GridLadderLifecycle,
    ladder_id: UUID,
) -> None:
    sdk.price = 84
    grid.process_symbol(SYMBOL)
    # The first breach was seen more than one candle ago.
    GridLadderCrud(session).update_status_with_context(
        ladder_id, GridLadderStatus.active, context_updates={"first_breach_at": 1}
    )
    sdk.requests.clear()

    grid.process_symbol(SYMBOL)

    assert sdk.writes() == [CANCEL_ALL]
    assert ladder_state(session, ladder_id) == {
        "status": "closed",
        "close_reason": "range_break_down",
        "realized_pnl": 0.0,
        "used_margin": 0.0,
        **CANCELLED_UNFILLED_LADDER,
    }


def test_conflicting_fills_on_both_sides_recover_by_flattening(
    sdk: FakeKucoinSdk,
    session: Session,
    grid: GridLadderLifecycle,
    ladder_id: UUID,
) -> None:
    fill(sdk, "kc-2")
    fill(sdk, "kc-3")
    sdk.requests.clear()

    grid.process_symbol(SYMBOL)

    # The two fills net to a flat position: nothing is left to close. The
    # errored buy level is valued at the mark price, 100.
    assert sdk.writes() == [CANCEL_ALL]
    assert ladder_state(session, ladder_id) == {
        "status": "closed",
        "close_reason": "error_recovery",
        "realized_pnl": 9.842,
        "used_margin": 0.0,
        "levels": [
            (0, "buy", "cancelled", 2, 0.0, "kc-1", None, 0.0),
            (1, "buy", "error", 2, 2.0, "kc-2", None, 0.0),
            NEUTRAL_CANCELLED,
            (3, "sell", "cancelled", 2, 0.0, "kc-3", None, 0.0),
            (4, "sell", "cancelled", 2, 0.0, "kc-4", None, 0.0),
        ],
        "orders": [
            ("kc-1", "entry", "buy", "CANCELED", 90.0, 2, 0.0, None),
            FILLED_BUY_95,
            *CANCELLED_SELLS,
        ],
    }


def test_an_order_kucoin_no_longer_knows_recovers_after_three_retries(
    sdk: FakeKucoinSdk,
    session: Session,
    grid: GridLadderLifecycle,
    ladder_id: UUID,
) -> None:
    del sdk.orders["kc-2"]
    sdk.requests.clear()

    grid.process_symbol(SYMBOL)
    grid.process_symbol(SYMBOL)
    assert sdk.writes() == []
    grid.process_symbol(SYMBOL)

    assert sdk.writes() == [CANCEL_ALL]
    assert ladder_state(session, ladder_id) == {
        "status": "closed",
        "close_reason": "error_recovery",
        "realized_pnl": 0.0,
        "used_margin": 0.0,
        **CANCELLED_UNFILLED_LADDER,
    }
    ladder = GridLadderCrud(session).get(ladder_id)
    assert ladder is not None
    assert [
        (log["order_id"], log["attempt"])
        for log in ladder.logs
        if isinstance(log, dict) and log.get("event") == "order_reconciliation_retry"
    ] == [("kc-2", 1), ("kc-2", 2), ("kc-2", 3)]


def test_contract_meta_is_read_from_the_contract(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    sdk = FakeKucoinSdk(multiplier=10, lot_size=1, taker_fee_rate=0.0006)
    monkeypatch.setattr(
        "api.grid_ladders.routes.KucoinFutures", lambda **kwargs: kucoin_client(sdk)
    )
    symbol_row = session.get(SymbolTable, SYMBOL)
    assert symbol_row is not None

    meta = _fetch_kucoin_futures_contract_meta(symbol_row)

    assert meta == GridContractMeta(
        multiplier=10,
        lot_size=1,
        qty_precision=0,
        taker_fee_rate=0.0006,
        min_notional=0,
    )
    assert sdk.endpoints() == ["get_symbol"]
