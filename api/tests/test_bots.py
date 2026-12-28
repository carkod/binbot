from unittest.mock import patch
from fastapi.testclient import TestClient
from pytest import fixture, mark, raises
from pybinbot import (
    BinbotErrors,
    BotModel,
    ExchangeId,
    GridLadderStatus,
    MarketType,
    QuoteAssets,
    Status,
)
from sqlmodel import Session, select
from sqlalchemy.exc import IntegrityError
from tests.fixtures.mock_bot_table import (
    mock_bot_data,
    mock_bot_data_active,
    mock_bot_data_superusdt,
    make_mock_bot_model,
    make_mock_bot_active_model,
    make_mock_bot_superusdt_model,
)
from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.crud.grid_ladder_crud import GridLadderCrud
from api.databases.tables.bot_table import BotTable
from api.databases.tables.deal_table import DealTable
from api.databases.tables.grid_ladder_table import GridLadderTable
from api.databases.tables.recovery_bot_table import RecoveryBotTable
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable
from uuid import UUID, uuid4


@fixture()
def bot_models():
    default_bot = make_mock_bot_model()
    active_bot = make_mock_bot_active_model()
    superusdt_bot = make_mock_bot_superusdt_model()

    epic_bot = make_mock_bot_model()
    epic_bot.id = UUID("44db75ee-15c2-4a48-a346-4ffdc3ac5506")
    epic_bot.pair = "EPICUSDC"
    epic_bot.fiat_order_size = 15

    return {
        "default": default_bot,
        "active": active_bot,
        "super": superusdt_bot,
        "epic": epic_bot,
    }


@fixture()
def mock_deal_gateway(bot_models):
    # Route tests do not run deals: stub the exchange's deal class so the
    # gateway builds without exchange clients.
    with (
        patch("api.deals.gateway.deal_class"),
        patch(
            "api.deals.gateway.DealGateway.open_deal", return_value=bot_models["epic"]
        ) as mock_open,
        patch(
            "api.deals.gateway.DealGateway.deactivation",
            return_value=bot_models["active"],
        ) as mock_deactivate,
    ):
        yield {"open": mock_open, "deactivate": mock_deactivate}


mock_id = "cff9e468-87ee-46fa-8678-17af132b8434"
mock_symbol = "ADXUSDC"


def test_get_one_by_id(client: TestClient):
    response = client.get(f"/bot/{mock_id}")

    assert response.status_code == 200
    content = response.json()
    # Check key fields instead of full equality due to UUID serialization
    assert content["data"]["pair"] == mock_bot_data["pair"]
    assert content["data"]["fiat"] == mock_bot_data["fiat"]
    assert content["data"]["fiat_order_size"] == mock_bot_data["fiat_order_size"]
    assert content["data"]["status"] == mock_bot_data["status"]


def test_get_one_by_symbol(client: TestClient):
    """
    Only ADAUSDC is active in the mock data
    """
    response = client.get(f"/bot/symbol/{mock_symbol}")

    assert response.status_code == 200
    content = response.json()
    # Check key fields instead of full equality due to UUID serialization
    assert content["data"]["pair"] == mock_bot_data["pair"]
    assert content["data"]["fiat"] == mock_bot_data["fiat"]
    assert content["data"]["fiat_order_size"] == mock_bot_data["fiat_order_size"]


def test_get_one_by_symbol_not_found(client: TestClient):
    """Test getting a bot by a symbol that doesn't exist"""
    non_existent_symbol = "NONEXISTENTUSDC"
    response = client.get(f"/bot/symbol/{non_existent_symbol}")

    assert response.status_code == 200
    content = response.json()
    assert content["error"] == 1
    assert "not found" in content["message"].lower()


def test_get_bots(client: TestClient):
    response = client.get("/bot")

    assert response.status_code == 200
    content = response.json()
    # Verify response structure
    assert isinstance(content["data"], list)
    assert len(content["data"]) > 0
    # Check first bot has expected fields
    assert "pair" in content["data"][0]
    assert "fiat" in content["data"][0]


def test_get_bots_lists_active_bots_before_newer_inactive_bots(
    client: TestClient, create_test_tables
):
    active_id = uuid4()
    inactive_id = uuid4()
    with Session(create_test_tables) as session:
        session.add(
            BotTable(
                id=active_id,
                pair="VISIBLEACTIVEUSDC",
                fiat="USDC",
                quote_asset=QuoteAssets.USDC,
                status=Status.active,
                created_at=1000,
                deal=DealTable(),
            )
        )
        session.add(
            BotTable(
                id=inactive_id,
                pair="NEWERINACTIVEUSDC",
                fiat="USDC",
                quote_asset=QuoteAssets.USDC,
                status=Status.inactive,
                created_at=2000,
                deal=DealTable(),
            )
        )
        session.commit()

    response = client.get("/bot", params={"limit": 2})

    assert response.status_code == 200
    pairs = [bot["pair"] for bot in response.json()["data"]]
    assert "VISIBLEACTIVEUSDC" in pairs
    assert "NEWERINACTIVEUSDC" not in pairs


def test_get_bots_filter_by_name(client: TestClient):
    """Test filtering bots by bot_name query parameter"""
    response = client.get("/bot", params={"bot_name": "Test bot 1"})

    assert response.status_code == 200
    content = response.json()
    assert isinstance(content["data"], list)
    assert len(content["data"]) == 1
    assert content["data"][0]["name"] == "Test bot 1"


def test_get_bots_filter_by_name_not_found(client: TestClient):
    """Test filtering bots by a name that doesn't match any bot"""
    response = client.get("/bot", params={"bot_name": "NonExistentBotName"})

    assert response.status_code == 200
    content = response.json()
    assert isinstance(content["data"], list)
    assert len(content["data"]) == 0


def test_get_algo_ranking(client: TestClient):
    """Test that /bot/algo-ranking returns a list of {name, count, bot_profit} items"""
    response = client.get("/bot/algo-ranking")

    assert response.status_code == 200
    content = response.json()
    assert "detail" in content
    assert isinstance(content["detail"], list)
    # All seeded bots have unique names so each count should be 1
    for item in content["detail"]:
        assert isinstance(item["name"], str)
        assert isinstance(item["count"], int)
        assert item["count"] >= 1
        assert isinstance(item["bot_profit"], float)


def test_get_algo_ranking_ordered_by_count(client: TestClient):
    """Test that /bot/algo-ranking results are ordered by bot_profit descending"""
    response = client.get("/bot/algo-ranking")

    assert response.status_code == 200
    content = response.json()
    profits = [item["bot_profit"] for item in content["detail"]]
    assert profits == sorted(profits, reverse=True)


@mark.parametrize("submitted,expected", [(None, 3), (1, 1), (4, 4), (5, 5)])
def test_bot_futures_leverage_uses_explicit_value_or_symbol_default(
    client: TestClient,
    create_test_tables,
    submitted,
    expected,
):
    pair = f"LEVERAGE{submitted}USDTM"
    with Session(create_test_tables) as session:
        session.add(SymbolTable(id=pair, futures_leverage=3))
        session.commit()
    payload = {"pair": pair, "fiat": "USDT", "market_type": "FUTURES"}
    if submitted is not None:
        payload["futures_leverage"] = submitted
    response = client.post("/bot", json=payload)
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["futures_leverage"] == expected
    bot_id = data["id"]
    with Session(create_test_tables) as session:
        row = session.get(BotTable, UUID(bot_id))
        assert row is not None
        assert row.futures_leverage == expected

    # Older clients omitting the new field must not reset a saved bot to 1x.
    payload.pop("futures_leverage", None)
    edited = client.put(f"/bot/{bot_id}", json=payload)
    assert edited.status_code == 200
    assert edited.json()["data"]["futures_leverage"] == expected
    edited = client.put(f"/bot/{bot_id}", json={**payload, "futures_leverage": 2})
    assert edited.status_code == 200
    assert client.get(f"/bot/{bot_id}").json()["data"]["futures_leverage"] == 2


def add_futures_symbol_with_limit(
    engine, pair: str, max_leverage: int, exchange_id: ExchangeId | None = None
) -> None:
    """A futures symbol whose default leverage is 5x, with a link that allows
    at most `max_leverage` (on the configured exchange by default)."""
    with Session(engine) as session:
        session.add(SymbolTable(id=pair, futures_leverage=5))
        session.add(
            SymbolExchangeTable(
                symbol_id=pair,
                exchange_id=exchange_id
                or AutotradeCrud(session).get_settings().exchange_id,
                max_leverage=max_leverage,
            )
        )
        session.commit()


@mark.parametrize(
    "submitted,expected,capped",
    [(None, 3, True), (5, 3, True), (2, 2, False)],
)
def test_futures_leverage_is_capped_at_the_markets_limit(
    client: TestClient, create_test_tables, submitted, expected, capped
):
    """Hyperliquid allows 3x on GALA: a 5x bot (from the symbol default or
    the request) is created at 3x, and the bot log says why."""
    pair = f"CAPPED{submitted}USDCM"
    add_futures_symbol_with_limit(create_test_tables, pair, max_leverage=3)
    payload = {"pair": pair, "fiat": "USDT", "market_type": "FUTURES"}
    if submitted is not None:
        payload["futures_leverage"] = submitted

    data = client.post("/bot", json=payload).json()["data"]

    assert data["futures_leverage"] == expected
    assert any("Leverage capped" in log for log in data["logs"]) is capped


def test_an_edit_cannot_raise_leverage_past_the_markets_limit(
    client: TestClient, create_test_tables
):
    pair = "EDITCAPUSDCM"
    add_futures_symbol_with_limit(create_test_tables, pair, max_leverage=3)
    payload = {
        "pair": pair,
        "fiat": "USDT",
        "market_type": "FUTURES",
        "futures_leverage": 2,
    }
    bot_id = client.post("/bot", json=payload).json()["data"]["id"]

    data = client.put(f"/bot/{bot_id}", json={**payload, "futures_leverage": 5}).json()[
        "data"
    ]

    assert data["futures_leverage"] == 3
    assert any("Leverage capped" in log for log in data["logs"])


def test_a_new_bot_takes_its_exchange_from_the_settings(
    client: TestClient, create_test_tables
):
    with Session(create_test_tables) as session:
        configured = AutotradeCrud(session).get_settings().exchange_id

    # The request cannot choose it: the settings decide where a bot trades.
    data = client.post(
        "/bot", json={"pair": "EXCHANGEUSDC", "exchange_id": "okx"}
    ).json()["data"]

    with Session(create_test_tables) as session:
        row = session.get(BotTable, UUID(data["id"]))
        assert row is not None
        assert row.exchange_id == configured


def test_another_exchanges_leverage_limit_does_not_cap_the_bot(
    client: TestClient, create_test_tables
):
    pair = "OTHERLIMITUSDCM"
    add_futures_symbol_with_limit(
        create_test_tables, pair, max_leverage=3, exchange_id=ExchangeId.HYPERLIQUID
    )

    data = client.post(
        "/bot", json={"pair": pair, "fiat": "USDT", "market_type": "FUTURES"}
    ).json()["data"]

    assert data["futures_leverage"] == 5


def test_create_bot_without_recovery_params_creates_no_recovery_row(
    client: TestClient, create_test_tables
):
    with Session(create_test_tables) as session:
        recovery_count_before = len(session.exec(select(RecoveryBotTable)).all())

    response = client.post(
        "/bot",
        json={
            **mock_bot_data_superusdt,
            "pair": "NO-RECOVERY-USDT",
            "name": "Bot without recovery params",
        },
    )

    assert response.status_code == 200
    content = response.json()["data"]
    assert content["recovery_mode_id"] is None
    assert content["recovery_params"] is None

    with Session(create_test_tables) as session:
        recovery_count_after = len(session.exec(select(RecoveryBotTable)).all())
        bot = session.get(BotTable, UUID(content["id"]))
        assert bot is not None
        assert bot.recovery_mode_id is None
        assert recovery_count_after == recovery_count_before


def test_recovery_params_api_lifecycle(client: TestClient, create_test_tables):
    create_payload = {
        **mock_bot_data_superusdt,
        "pair": "RECOVERY-LIFECYCLE-USDT",
        "name": "Recovery lifecycle bot",
        "recovery_params": {
            "reversal_path": "source",
            "source_contracts": 12,
            "source_loss_fiat": 4.75,
            "stop_loss_pct": 6.5,
        },
    }
    create_response = client.post("/bot", json=create_payload)

    assert create_response.status_code == 200
    created = create_response.json()["data"]
    bot_id = created["id"]
    recovery_id = created["recovery_mode_id"]
    assert recovery_id is not None
    assert created["recovery_params"] == {
        "id": recovery_id,
        "source_bot_id": None,
        "source_close_order_id": None,
        "reversal_path": "source",
        "source_contracts": 12,
        "source_loss_fiat": 4.75,
        "stop_loss_pct": 6.5,
        "created_at": created["recovery_params"]["created_at"],
        "updated_at": created["recovery_params"]["updated_at"],
    }

    get_response = client.get(f"/bot/{bot_id}")
    assert get_response.status_code == 200
    fetched = get_response.json()["data"]
    assert fetched["recovery_mode_id"] == recovery_id
    assert fetched["recovery_params"]["source_loss_fiat"] == 4.75

    omitted_payload = {
        **mock_bot_data_superusdt,
        "pair": "RECOVERY-LIFECYCLE-USDT",
        "name": "Recovery lifecycle bot edited",
    }
    omitted_response = client.put(f"/bot/{bot_id}", json=omitted_payload)
    assert omitted_response.status_code == 200
    omitted = omitted_response.json()["data"]
    assert omitted["recovery_mode_id"] == recovery_id
    assert omitted["recovery_params"]["source_loss_fiat"] == 4.75

    update_payload = {
        **omitted_payload,
        "recovery_params": {
            "reversal_path": "recovery",
            "source_contracts": 9,
            "source_loss_fiat": 3.25,
            "stop_loss_pct": 8,
        },
    }
    update_response = client.put(f"/bot/{bot_id}", json=update_payload)
    assert update_response.status_code == 200
    updated = update_response.json()["data"]
    assert updated["recovery_mode_id"] == recovery_id
    assert updated["recovery_params"]["id"] == recovery_id
    assert updated["recovery_params"]["reversal_path"] == "recovery"
    assert updated["recovery_params"]["source_contracts"] == 9
    assert updated["recovery_params"]["source_loss_fiat"] == 3.25
    assert updated["recovery_params"]["stop_loss_pct"] == 8

    clear_response = client.put(
        f"/bot/{bot_id}",
        json={**omitted_payload, "recovery_params": None},
    )
    assert clear_response.status_code == 200
    cleared = clear_response.json()["data"]
    assert cleared["recovery_mode_id"] is None
    assert cleared["recovery_params"] is None

    with Session(create_test_tables) as session:
        assert session.get(RecoveryBotTable, UUID(recovery_id)) is None


def test_recovery_row_cannot_be_shared_by_two_bots(create_test_tables):
    recovery_id = uuid4()
    first_bot_id = uuid4()
    second_bot_id = uuid4()

    with Session(create_test_tables) as session:
        session.add(RecoveryBotTable(id=recovery_id))
        session.add(
            BotTable(
                id=first_bot_id,
                pair="UNIQUE-RECOVERY-ONE-USDT",
                recovery_mode_id=recovery_id,
            )
        )
        session.commit()

        session.add(
            BotTable(
                id=second_bot_id,
                pair="UNIQUE-RECOVERY-TWO-USDT",
                recovery_mode_id=recovery_id,
            )
        )
        with raises(IntegrityError):
            session.commit()
        session.rollback()

        first_bot = session.get(BotTable, first_bot_id)
        recovery = session.get(RecoveryBotTable, recovery_id)
        assert first_bot is not None
        assert recovery is not None
        session.delete(first_bot)
        session.commit()
        assert session.get(RecoveryBotTable, recovery_id) is None


def test_create_bot_rejects_active_grid_ladder_for_same_symbol_and_logs(
    client: TestClient, create_test_tables
):
    ladder_id = UUID("11111111-1111-1111-1111-111111111111")
    with Session(create_test_tables) as session:
        session.add(
            GridLadderTable(
                id=ladder_id,
                symbol="EPICUSDC",
                fiat="USDC",
                exchange=ExchangeId.KUCOIN,
                market_type=MarketType.FUTURES,
                algorithm_name="fixed_grid",
                status=GridLadderStatus.active,
                range_low=90,
                range_high=110,
                grid_step=5,
                level_count=5,
                total_margin=100,
                reserved_margin=100,
                breakout_low=85,
                breakout_high=115,
            )
        )
        session.commit()

    response = client.post(
        "/bot",
        json={
            **mock_bot_data_superusdt,
            "pair": "EPICUSDC",
            "market_type": "FUTURES",
        },
    )

    assert response.status_code == 400
    assert "active grid ladder" in response.json()["detail"]
    with Session(create_test_tables) as session:
        ladder = GridLadderCrud(session).get(ladder_id)
        assert ladder is not None
        assert any("Rejected bot create" in log for log in ladder.logs)


INACTIVE_REASON = "KuCoin scheduled delisting at 2026-12-07T07:00:00Z"


def add_symbol(engine, pair: str, active: bool) -> None:
    with Session(engine) as session:
        session.add(
            SymbolTable(
                id=pair,
                active=active,
                blacklist_reason="" if active else INACTIVE_REASON,
            )
        )
        exchange_id = AutotradeCrud(session).get_settings().exchange_id
        session.add(SymbolExchangeTable(symbol_id=pair, exchange_id=exchange_id))
        session.commit()


def set_symbol_active(engine, pair: str, active: bool) -> None:
    with Session(engine) as session:
        symbol = session.get(SymbolTable, pair)
        assert symbol is not None
        symbol.active = active
        symbol.blacklist_reason = "" if active else INACTIVE_REASON
        session.add(symbol)
        session.commit()


def test_inactive_symbol_cannot_create_a_new_bot(
    client: TestClient, create_test_tables
):
    pair = "DELISTEDUSDTM"
    add_symbol(create_test_tables, pair, active=False)

    response = client.post(
        "/bot", json={"pair": pair, "fiat": "USDT", "market_type": "FUTURES"}
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "not an active symbol" in detail
    assert INACTIVE_REASON in detail
    with Session(create_test_tables) as session:
        assert not session.exec(select(BotTable).where(BotTable.pair == pair)).all()


@mark.parametrize("status", [Status.inactive, Status.error])
def test_inactive_symbol_refuses_activation_that_opens_a_new_trade(
    client: TestClient, create_test_tables, mock_deal_gateway, status
):
    pair = f"DELIST{status.value.upper()}USDTM"
    add_symbol(create_test_tables, pair, active=True)
    created = client.post(
        "/bot", json={"pair": pair, "fiat": "USDC", "market_type": "FUTURES"}
    )
    bot_id = created.json()["data"]["id"]
    with Session(create_test_tables) as session:
        row = session.get(BotTable, UUID(bot_id))
        assert row is not None
        row.status = status
        session.add(row)
        session.commit()
    set_symbol_active(create_test_tables, pair, active=False)

    response = client.post(f"/bot/activate/{bot_id}")

    assert response.json()["error"] == 1
    assert "not an active symbol" in response.json()["message"]
    mock_deal_gateway["open"].assert_not_called()


def test_a_completed_bot_is_never_reactivated(
    client: TestClient, create_test_tables, mock_deal_gateway
):
    pair = "DONEUSDTM"
    add_symbol(create_test_tables, pair, active=True)
    created = client.post(
        "/bot", json={"pair": pair, "fiat": "USDC", "market_type": "FUTURES"}
    )
    bot_id = created.json()["data"]["id"]
    with Session(create_test_tables) as session:
        row = session.get(BotTable, UUID(bot_id))
        assert row is not None
        row.status = Status.completed
        session.add(row)
        session.commit()

    response = client.post(f"/bot/activate/{bot_id}")

    assert response.json()["error"] == 1
    assert "can't be reactivated" in response.json()["message"]
    mock_deal_gateway["open"].assert_not_called()


@mark.parametrize("status", [Status.active, Status.pending])
def test_inactive_symbol_still_lets_an_open_trade_be_managed(
    client: TestClient, create_test_tables, mock_deal_gateway, status
):
    pair = f"OPEN{status.value.upper()}USDTM"
    add_symbol(create_test_tables, pair, active=True)
    created = client.post(
        "/bot", json={"pair": pair, "fiat": "USDC", "market_type": "FUTURES"}
    )
    bot_id = created.json()["data"]["id"]
    with Session(create_test_tables) as session:
        row = session.get(BotTable, UUID(bot_id))
        assert row is not None
        row.status = status
        session.add(row)
        session.commit()
    set_symbol_active(create_test_tables, pair, active=False)

    response = client.post(f"/bot/activate/{bot_id}")

    assert response.json()["error"] == 0
    mock_deal_gateway["open"].assert_called_once()


def test_edit_bot(client: TestClient):
    response = client.put(
        "/bot/cff9e468-87ee-46fa-8678-17af132b8434", json=mock_bot_data
    )

    assert response.status_code == 200
    content = response.json()
    # Check key fields instead of full equality due to UUID serialization
    assert content["data"]["pair"] == mock_bot_data["pair"]
    assert content["data"]["fiat"] == mock_bot_data["fiat"]
    assert content["data"]["fiat_order_size"] == mock_bot_data["fiat_order_size"]


def test_edit_active_bot_persists_trailing_percentages(client: TestClient):
    bot_id = mock_bot_data_active["id"]
    payload = {
        **mock_bot_data_active,
        "trailing_profit": 4.5,
        "trailing_deviation": 1.25,
    }

    response = client.put(f"/bot/{bot_id}", json=payload)

    assert response.status_code == 200
    assert response.json()["data"]["trailing_profit"] == 4.5
    assert response.json()["data"]["trailing_deviation"] == 1.25

    refreshed = client.get(f"/bot/{bot_id}")
    assert refreshed.status_code == 200
    assert refreshed.json()["data"]["trailing_profit"] == 4.5
    assert refreshed.json()["data"]["trailing_deviation"] == 1.25


def test_delete_bot(client: TestClient):
    # Use dedicated test bot IDs that won't affect other tests
    delete_ids = [
        "00000000-0000-0000-0000-000000000001",  # Test bot for deletion 1
        "00000000-0000-0000-0000-000000000002",  # Test bot for deletion 2
    ]
    response = client.request("DELETE", "/bot", json={"ids": delete_ids})

    assert response.status_code == 200
    content = response.json()
    assert content["message"] == "Successfully deleted bots."


def test_activate_by_id(client: TestClient, mock_deal_gateway, bot_models):
    mock_activate_id = "44db75ee-15c2-4a48-a346-4ffdc3ac5506"
    response = client.post(f"/bot/activate/{mock_activate_id}")

    assert response.status_code == 200
    content = response.json()
    assert content["data"]["pair"] == bot_models["epic"].pair
    assert content["data"]["fiat"] == bot_models["epic"].fiat
    assert content["data"]["fiat_order_size"] == bot_models["epic"].fiat_order_size
    assert client.get(f"/bot/activate/{mock_activate_id}").status_code == 405


def test_deactivate(client: TestClient, mock_deal_gateway, bot_models):
    deactivate_id = "ebda4958-837c-4544-bf97-9bf449698152"
    response = client.post(f"/bot/deactivate/{deactivate_id}")

    assert response.status_code == 200
    content = response.json()
    assert content["data"]["pair"] == bot_models["active"].pair
    assert content["data"]["fiat"] == bot_models["active"].fiat
    assert content["data"]["fiat_order_size"] == bot_models["active"].fiat_order_size
    mock_deal_gateway["deactivate"].assert_called_once_with(algorithmic_close=False)
    assert client.delete(f"/bot/deactivate/{deactivate_id}").status_code == 405


def test_deactivate_algorithmic_close(
    client: TestClient, mock_deal_gateway, bot_models
):
    deactivate_id = "ebda4958-837c-4544-bf97-9bf449698152"
    response = client.post(f"/bot/deactivate/{deactivate_id}?algorithmic_close=true")

    assert response.status_code == 200
    content = response.json()
    assert content["data"]["pair"] == bot_models["active"].pair
    assert content["data"]["fiat"] == bot_models["active"].fiat
    assert content["data"]["fiat_order_size"] == bot_models["active"].fiat_order_size
    mock_deal_gateway["deactivate"].assert_called_once_with(algorithmic_close=True)


def test_post_bot_errors_str(client: TestClient):
    """
    Test submitting bot errors with a single string
    """
    payload = {"errors": "failed to create bot"}

    response = client.post(f"/bot/errors/{mock_id}", json=payload)

    assert response.status_code == 200
    content = response.json()
    assert content["message"] == "Errors posted successfully."


def test_post_bot_errors_list(client: TestClient):
    """
    Test submitting bot errors with a list of strings
    """
    payload = {"errors": ["failed to create bot", "failed to create deal"]}

    response = client.post(f"/bot/errors/{mock_id}", json=payload)

    assert response.status_code == 200
    content = response.json()
    assert content["message"] == "Errors posted successfully."


def test_get_public_bots(client: TestClient):
    """
    Test the /bot/public endpoint returns top 4 bots by net profit percentage,
    redacts confidential fields, and has the correct response structure.
    """
    response = client.get("/bot/public")
    assert response.status_code == 200
    content = response.json()
    assert "data" in content
    assert isinstance(content["data"], list)
    # Should return at most 4 bots
    assert len(content["data"]) <= 4
    for bot in content["data"]:
        # Confidential fields should be redacted
        assert bot["id"] == "redacted"
        assert bot["logs"] == []
        assert bot["orders"] == []
        # Should have profit-related fields
        assert "deal" in bot
        assert "opening_price" in bot["deal"]
        assert "closing_price" in bot["deal"] or "current_price" in bot["deal"]


@fixture()
def saved_futures_bot(client: TestClient, create_test_tables):
    """A futures bot with settings that differ from every BotBase default."""
    pair = f"PARTIAL{uuid4().hex[:6].upper()}USDTM"
    with Session(create_test_tables) as session:
        session.add(SymbolTable(id=pair, futures_leverage=3))
        session.commit()
    created = client.post(
        "/bot",
        json={
            "pair": pair,
            "fiat": "USDT",
            "market_type": "FUTURES",
            "name": "agent",
            "position": "short",
            "stop_loss": 3,
            "take_profit": 5,
            "trailing": True,
            "trailing_profit": 4,
            "trailing_deviation": 2,
            "fiat_order_size": 25,
            "futures_leverage": 2,
        },
    )
    assert created.status_code == 200
    return created.json()["data"]


def test_a_partial_edit_changes_only_the_fields_sent(
    client: TestClient, saved_futures_bot
):
    """The old body validated as a whole BotBase and reset what it omitted."""
    bot_id = saved_futures_bot["id"]

    response = client.put(f"/bot/{bot_id}", json={"stop_loss": 2.5})

    assert response.status_code == 200
    after = client.get(f"/bot/{bot_id}").json()["data"]
    assert after["stop_loss"] == 2.5
    for field in (
        "name",
        "market_type",
        "position",
        "fiat",
        "status",
        "take_profit",
        "trailing",
        "trailing_profit",
        "trailing_deviation",
        "fiat_order_size",
        "futures_leverage",
    ):
        assert after[field] == saved_futures_bot[field], field


def test_a_partial_edit_can_change_several_fields_and_switch_trailing_off(
    client: TestClient, saved_futures_bot
):
    bot_id = saved_futures_bot["id"]

    response = client.put(
        f"/bot/{bot_id}", json={"trailing": False, "take_profit": 6.5}
    )

    assert response.status_code == 200
    after = client.get(f"/bot/{bot_id}").json()["data"]
    assert after["trailing"] is False and after["take_profit"] == 6.5
    assert after["stop_loss"] == 3 and after["name"] == "agent"
    assert after["trailing_profit"] == 4


def test_an_empty_edit_changes_nothing(client: TestClient, saved_futures_bot):
    bot_id = saved_futures_bot["id"]

    response = client.put(f"/bot/{bot_id}", json={})

    assert response.status_code == 200
    after = client.get(f"/bot/{bot_id}").json()["data"]
    for field in ("name", "stop_loss", "trailing", "market_type", "position", "status"):
        assert after[field] == saved_futures_bot[field], field


def test_a_whole_bot_body_from_the_terminal_still_replaces_everything_it_sends(
    client: TestClient, saved_futures_bot
):
    bot_id = saved_futures_bot["id"]
    body = {
        **saved_futures_bot,
        "stop_loss": 1.5,
        "trailing_profit": 3,
        "name": "terminal",
    }

    response = client.put(f"/bot/{bot_id}", json=body)

    assert response.status_code == 200
    after = client.get(f"/bot/{bot_id}").json()["data"]
    assert after["stop_loss"] == 1.5 and after["trailing_profit"] == 3
    assert after["name"] == "terminal"


@mark.parametrize(
    "fields",
    [{"stop_loss": 500}, {"futures_leverage": 9}, {"position": "sideways"}],
)
def test_a_partial_edit_with_an_invalid_value_is_rejected_and_changes_nothing(
    client: TestClient, saved_futures_bot, fields
):
    bot_id = saved_futures_bot["id"]

    response = client.put(f"/bot/{bot_id}", json=fields)

    assert response.status_code == 422
    after = client.get(f"/bot/{bot_id}").json()["data"]
    assert after["stop_loss"] == 3 and after["position"] == "short"


def test_a_partial_edit_that_makes_the_bot_inconsistent_is_rejected(
    client: TestClient, saved_futures_bot
):
    bot_id = saved_futures_bot["id"]

    # A conditional limit entry needs a positive entry price.
    response = client.put(f"/bot/{bot_id}", json={"entry_mode": "conditional_limit"})

    assert response.status_code == 422
    assert "entry_price" in str(response.json()["detail"])


def test_a_client_that_still_sends_signal_id_can_create_and_edit(
    client: TestClient,
):
    """pybinbot's bot model has the field, so clients can still send it."""
    created = client.post(
        "/bot", json={**mock_bot_data_superusdt, "signal_id": 9001}
    ).json()
    assert created["error"] == 0

    bot_id = created["data"]["id"]
    response = client.put(f"/bot/{bot_id}", json={"signal_id": 7, "name": "edited"})

    assert response.status_code == 200
    saved = client.get(f"/bot/{bot_id}").json()["data"]
    assert (saved["name"], saved["signal_id"]) == ("edited", None)


def test_a_partial_edit_can_clear_a_field_that_may_be_empty(
    client: TestClient, saved_futures_bot
):
    bot_id = saved_futures_bot["id"]
    assert client.put(f"/bot/{bot_id}", json={"entry_price": 7}).status_code == 200

    response = client.put(f"/bot/{bot_id}", json={"entry_price": None})

    assert response.status_code == 200
    assert client.get(f"/bot/{bot_id}").json()["data"]["entry_price"] is None


# What streaming persists before it submits the entry order to the exchange.
STREAMING_ENTRY_OID = "streaming-entry-oid"


@mark.parametrize("body", ["partial", "whole"])
def test_an_edit_does_not_overwrite_a_deal_change_committed_while_it_runs(
    client: TestClient, create_test_tables, saved_futures_bot, monkeypatch, body
):
    """Streaming records the entry order's client id after the edit read the bot.

    The edit used to copy the whole deal from its earlier read and erase it.
    """
    bot_id = saved_futures_bot["id"]
    original = BotModel.dump_from_table.__func__  # type: ignore[attr-defined]
    fired: list[int] = []

    def streaming_commits_first(cls, row):
        if not fired:
            fired.append(1)
            with Session(create_test_tables) as session:
                stored = session.get(BotTable, UUID(bot_id))
                assert stored is not None
                stored.deal.entry_client_oid = STREAMING_ENTRY_OID
                session.add(stored)
                session.commit()
        return original(cls, row)

    monkeypatch.setattr(
        BotModel, "dump_from_table", classmethod(streaming_commits_first)
    )
    payload = (
        {"stop_loss": 2.5}
        if body == "partial"
        else {**saved_futures_bot, "stop_loss": 2.5}
    )

    response = client.put(f"/bot/{bot_id}", json=payload)

    assert response.status_code == 200 and fired
    with Session(create_test_tables) as session:
        stored = session.get(BotTable, UUID(bot_id))
        assert stored is not None
        assert stored.stop_loss == 2.5
        assert stored.deal.entry_client_oid == STREAMING_ENTRY_OID


def test_an_edit_never_rewrites_the_deal_or_the_orders(
    client: TestClient, create_test_tables, saved_futures_bot
):
    bot_id = saved_futures_bot["id"]
    with Session(create_test_tables) as session:
        stored = session.get(BotTable, UUID(bot_id))
        assert stored is not None
        stored.deal.opening_price = 101.5
        stored.deal.entry_client_oid = None
        session.add(stored)
        session.commit()

    assert client.put(f"/bot/{bot_id}", json={"stop_loss": 1.5}).status_code == 200

    with Session(create_test_tables) as session:
        stored = session.get(BotTable, UUID(bot_id))
        assert stored is not None
        assert stored.deal.opening_price == 101.5 and stored.stop_loss == 1.5


def test_editing_a_missing_or_closed_bot_is_not_found(
    client: TestClient, create_test_tables, saved_futures_bot
):
    """The same error `get_one` raised before, which excludes closed bots."""
    with raises(BinbotErrors, match="Bot not found"):
        client.put(f"/bot/{uuid4()}", json={"stop_loss": 2})
    bot_id = saved_futures_bot["id"]
    with Session(create_test_tables) as session:
        stored = session.get(BotTable, UUID(bot_id))
        assert stored is not None
        stored.status = Status.closed
        session.add(stored)
        session.commit()

    with raises(BinbotErrors, match="Bot not found"):
        client.put(f"/bot/{bot_id}", json={"stop_loss": 2})
