"""The /paper-trading routes.

Only Hyperliquid's market data is faked; the deal code, the simulated exchange
and the paper tables are the real ones.
"""

from collections.abc import Generator
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pybinbot import (
    BinbotApi,
    BotBase,
    DealType,
    ExchangeId,
    MarketType,
    OrderStatus,
    Position,
    Status,
)
from sqlmodel import Session, col, delete, func, select

from api.databases.crud.symbols_crud import SymbolsCrud
from api.databases.tables.bot_table import BotTable, PaperBotTable
from api.databases.tables.deal_table import PaperDealTable
from api.databases.tables.order_table import PaperOrderTable
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable
from api.exchange_apis.simulated.hyperliquid import SimulatedHyperliquidFutures
from api.main import app
from api.tests.test_paper_simulator import Market, live_streaming
from streaming.paper import PaperStreaming
from streaming.position_manager import PositionManager


@pytest.fixture
def market(monkeypatch: pytest.MonkeyPatch) -> Market:
    market = Market()
    market.install(monkeypatch)
    return market


@pytest.fixture(autouse=True)
def empty_paper_bots(create_test_tables) -> None:
    """The open bot limits count every paper bot in the shared database, so
    bots left by other tests are removed."""
    with Session(create_test_tables) as session:
        for bot in session.exec(select(PaperBotTable)).unique().all():
            session.delete(bot)
        session.commit()


@pytest.fixture
def make_pair(create_test_tables) -> Generator:
    pairs: list[str] = []

    def make(
        *, active: bool = True, exchange_id: ExchangeId = ExchangeId.HYPERLIQUID
    ) -> str:
        symbol = f"PT{uuid4().hex[:8]}".upper()
        pair = f"{symbol}USDC"
        with Session(create_test_tables) as session:
            session.add(SymbolTable(id=pair, active=active, quote_asset="USDC"))
            session.add(
                SymbolExchangeTable(
                    symbol_id=pair,
                    exchange_id=exchange_id,
                    instrument_id=symbol,
                    price_precision=2,
                    qty_precision=2,
                )
            )
            session.commit()
        pairs.append(pair)
        return pair

    yield make
    with Session(create_test_tables) as session:
        session.exec(
            delete(SymbolExchangeTable).where(
                col(SymbolExchangeTable.symbol_id).in_(pairs)
            )
        )
        session.exec(delete(SymbolTable).where(col(SymbolTable.id).in_(pairs)))
        session.commit()


def payload(pair: str, **fields) -> dict:
    return BotBase(
        pair=pair,
        fiat="USDC",
        market_type=MarketType.FUTURES,
        position=Position.long,
        fiat_order_size=100,
        stop_loss=3,
        **fields,
    ).model_dump(mode="json", exclude_unset=True)


def create(client: TestClient, pair: str) -> str:
    response = client.post("/paper-trading", json=payload(pair))
    assert response.status_code == 200, response.text
    return response.json()["data"]["id"]


def test_create_activate_deactivate_round_trip(
    client: TestClient, market: Market, make_pair, create_test_tables
):
    market.funding_rate = 0.001
    pair = make_pair()
    with Session(create_test_tables) as session:
        live_before = session.exec(select(func.count()).select_from(BotTable)).one()
    bot_id = create(client, pair)

    activated = client.post(f"/paper-trading/activate/{bot_id}").json()
    assert activated["error"] == 0, activated["message"]
    # As for a live bot, streaming confirms the fill and activates it.
    assert activated["data"]["status"] == "pending"
    assert activated["data"]["exchange_id"] == "hyperliquid"
    assert client.get("/paper-trading/active-pairs").json()["data"] == [pair]
    symbols: Any = SymbolsCrud(ExchangeId.HYPERLIQUID)
    PositionManager(PaperStreaming(live_streaming(symbols)), pair).process_deal()
    active = client.get(f"/paper-trading/{bot_id}").json()["data"]
    assert active["status"] == "active"
    assert active["deal"]["opening_price"] == pytest.approx(100.1)

    edited = client.put(f"/paper-trading/{bot_id}", json={"stop_loss": 2}).json()
    assert edited["data"]["stop_loss"] == 2
    updated = client.post(f"/paper-trading/activate/{bot_id}").json()
    assert updated["message"] == "Successfully updated bot."

    market.pass_minutes(60)
    market.price = 101
    closed = client.post(
        f"/paper-trading/deactivate/{bot_id}", params={"algorithmic_close": True}
    ).json()
    assert closed["error"] == 0, closed["message"]
    assert closed["data"]["status"] == "completed"
    assert closed["data"]["orders"][-1]["deal_type"] == "algorithmic_close"

    deal = client.get(f"/paper-trading/{bot_id}").json()["data"]["deal"]
    assert deal["closing_price"] == pytest.approx(market.price - 0.1)
    assert deal["total_commissions"] > 0
    assert deal["total_funding"] < 0
    listed = client.get("/paper-trading", params={"status": "completed"}).json()
    assert [bot["deal"]["total_funding"] for bot in listed["data"]] == [
        deal["total_funding"]
    ]
    with Session(create_test_tables) as session:
        assert (
            session.exec(select(func.count()).select_from(BotTable)).one()
            == live_before
        )


def test_one_open_paper_bot_per_pair(client: TestClient, market: Market, make_pair):
    pair = make_pair()
    first, second = create(client, pair), create(client, pair)
    client.post(f"/paper-trading/activate/{first}")

    refused = client.post(f"/paper-trading/activate/{second}").json()

    assert refused["error"] == 1
    assert "already open" in refused["message"]
    # Closing the refused bot must leave the open bot's position alone.
    closed = client.post(f"/paper-trading/deactivate/{second}").json()
    assert closed["error"] == 1
    assert client.get(f"/paper-trading/{first}").json()["data"]["status"] == "pending"


def test_open_paper_bots_are_limited_by_the_paper_settings(
    client: TestClient, market: Market, make_pair
):
    # The paper settings allow 2; the live settings allow 1.
    bots = [create(client, make_pair()) for _ in range(3)]

    results = [client.post(f"/paper-trading/activate/{bot}").json() for bot in bots]

    assert [result["error"] for result in results] == [0, 0, 1]
    assert "limit of 2" in results[2]["message"]


def test_only_paper_bots_without_a_trade_can_be_deleted(
    client: TestClient, market: Market, make_pair
):
    idle, trading = create(client, make_pair()), create(client, make_pair())
    client.post(f"/paper-trading/activate/{trading}")

    refused = client.request("DELETE", "/paper-trading", json={"ids": [idle, trading]})

    assert refused.status_code == 400
    assert "Deactivate" in refused.json()["detail"]
    assert get_bot(client, idle)["id"] == idle

    deleted = client.request("DELETE", "/paper-trading", json={"ids": [idle]})

    assert deleted.status_code == 200, deleted.text
    assert client.get(f"/paper-trading/{idle}").json()["error"] == 1


def test_deleting_a_paper_bot_deletes_its_deal_and_orders(
    client: TestClient, market: Market, make_pair, create_test_tables
):
    bot_id = create(client, make_pair())
    client.post(f"/paper-trading/activate/{bot_id}")
    client.post(f"/paper-trading/deactivate/{bot_id}")
    with Session(create_test_tables) as session:
        bot = session.get(PaperBotTable, UUID(bot_id))
        assert bot is not None
        deal_id = bot.deal_id
        order_ids = [order.id for order in bot.orders]
    assert len(order_ids) == 2

    client.request("DELETE", "/paper-trading", json={"ids": [bot_id]})

    with Session(create_test_tables) as session:
        assert session.get(PaperDealTable, deal_id) is None
        assert [session.get(PaperOrderTable, i) for i in order_ids] == [None, None]


def test_paper_bots_need_an_active_futures_symbol(client: TestClient, make_pair):
    inactive = client.post("/paper-trading", json=payload(make_pair(active=False)))
    assert inactive.status_code == 400

    spot = payload(make_pair()) | {"market_type": "SPOT"}
    response = client.post("/paper-trading", json=spot)
    assert response.status_code == 422
    assert "futures only" in response.json()["detail"]


def test_paper_settings_are_kept_apart_from_live_settings(client: TestClient):
    url = "/autotrade-settings/paper-trading"
    live = client.get("/autotrade-settings/bots").json()["data"]
    before = client.get(url).json()["data"]
    assert before["exchange_id"] == "hyperliquid"

    response = client.put(url, json=before | {"base_order_size": 40})

    assert response.status_code == 200, response.text
    assert client.get(url).json()["data"]["base_order_size"] == 40
    assert client.get("/autotrade-settings/bots").json()["data"] == live
    client.put(url, json=before)


def stream(pair: str) -> None:
    """One streaming tick of the paper bot on this pair."""
    symbols: Any = SymbolsCrud(ExchangeId.HYPERLIQUID)
    PositionManager(PaperStreaming(live_streaming(symbols)), pair).process_deal()


def set_status(engine, bot_id: str, status: Status) -> None:
    with Session(engine) as session:
        bot = session.get(PaperBotTable, UUID(bot_id))
        assert bot is not None
        bot.status = status
        session.add(bot)
        session.commit()


def get_bot(client: TestClient, bot_id: str) -> dict:
    return client.get(f"/paper-trading/{bot_id}").json()["data"]


def test_an_expired_paper_bot_cannot_close_its_replacement(
    client: TestClient, market: Market, make_pair, create_test_tables
):
    pair = make_pair()
    expired, replacement = create(client, pair), create(client, pair)
    # As streaming leaves an entry that expired without a fill.
    with Session(create_test_tables) as session:
        session.add(
            PaperOrderTable(
                bot_id=UUID(expired),
                order_id=f"expired-{expired}",
                order_type="limit",
                time_in_force="GTC",
                timestamp=market.now_ms,
                order_side="buy",
                pair=pair,
                qty=0,
                status=OrderStatus.EXPIRED,
                price=99,
                deal_type=DealType.base_order,
            )
        )
        session.commit()
    set_status(create_test_tables, expired, Status.error)
    client.post(f"/paper-trading/activate/{replacement}")
    stream(pair)

    closed = client.post(f"/paper-trading/deactivate/{expired}").json()

    assert closed["error"] == 1
    assert SimulatedHyperliquidFutures().get_position(pair.removesuffix("USDC"))
    assert get_bot(client, replacement)["status"] == "active"


def test_a_paper_bot_in_error_that_holds_a_position_can_be_closed(
    client: TestClient, market: Market, make_pair, create_test_tables
):
    pair = make_pair()
    bot_id = create(client, pair)
    client.post(f"/paper-trading/activate/{bot_id}")
    stream(pair)
    set_status(create_test_tables, bot_id, Status.error)

    closed = client.post(f"/paper-trading/deactivate/{bot_id}").json()

    assert closed["error"] == 0, closed["message"]
    assert not SimulatedHyperliquidFutures().get_position(pair.removesuffix("USDC"))


def test_closing_before_streaming_saw_the_fill_keeps_the_entry(
    client: TestClient, market: Market, make_pair
):
    market.funding_rate = 0.001
    bot_id = create(client, make_pair())
    client.post(f"/paper-trading/activate/{bot_id}")
    market.pass_minutes(60)

    closed = client.post(f"/paper-trading/deactivate/{bot_id}").json()

    assert closed["error"] == 0, closed["message"]
    bot = get_bot(client, bot_id)
    assert bot["status"] == "completed"
    assert bot["deal"]["opening_price"] == pytest.approx(100.1)
    assert bot["deal"]["opening_qty"] == bot["deal"]["closing_qty"] > 0
    assert bot["deal"]["total_funding"] < 0
    assert bot["orders"][0]["status"] == "FILLED"


def test_the_pair_of_a_paper_trade_cannot_change(
    client: TestClient, market: Market, make_pair
):
    pair, other = make_pair(), make_pair()
    bot_id = create(client, pair)
    client.post(f"/paper-trading/activate/{bot_id}")

    for change in ({"pair": other}, {"market_type": "SPOT"}):
        response = client.put(f"/paper-trading/{bot_id}", json=change)
        assert response.status_code in (400, 422), response.text

    assert get_bot(client, bot_id)["pair"] == pair
    resent = client.put(f"/paper-trading/{bot_id}", json={"pair": pair})
    assert resent.status_code == 200


def test_paper_bots_need_a_hyperliquid_contract(client: TestClient, make_pair):
    kucoin_only = make_pair(exchange_id=ExchangeId.KUCOIN)

    created = client.post("/paper-trading", json=payload(kucoin_only))

    assert created.status_code == 400
    assert "not listed on Hyperliquid" in created.json()["detail"]
    bot_id = create(client, make_pair())
    edited = client.put(f"/paper-trading/{bot_id}", json={"pair": kucoin_only})
    assert edited.status_code == 400


def test_every_pybinbot_paper_path_is_served(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(BinbotApi, "_login_service_account", lambda _: None)
    api = BinbotApi("http://binbot", "email", "password")
    routes = {
        (method, path)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
    }
    expected = {
        ("get", api.bb_paper_trading_url),
        ("post", api.bb_paper_trading_url),
        ("put", f"{api.bb_paper_trading_url}/{{bot_id}}"),
        ("post", f"{api.bb_activate_paper_bot_url}/{{bot_id}}"),
        ("post", f"{api.bb_deactivate_paper_bot_url}/{{bot_id}}"),
        ("get", api.bb_paper_active_pairs),
        ("get", api.bb_paper_autotrade_settings_url),
    }

    assert {(m, url.removeprefix("http://binbot")) for m, url in expected} <= routes


def test_a_copied_completed_paper_bot_starts_inactive(client: TestClient, make_pair):
    response = client.post(
        "/paper-trading", json=payload(make_pair()) | {"status": "completed"}
    )

    assert response.json()["data"]["status"] == "inactive"


def test_paper_bots_are_always_settled_in_usdc(client: TestClient, make_pair):
    response = client.post(
        "/paper-trading", json=payload(make_pair()) | {"fiat": "USDT"}
    )

    assert response.json()["data"]["fiat"] == "USDC"
