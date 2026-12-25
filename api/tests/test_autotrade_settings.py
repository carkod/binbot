from contextlib import contextmanager
from fastapi.testclient import TestClient
from typing import Generator
from unittest.mock import MagicMock, patch

from pybinbot import BinbotErrors, CloseConditions, ExchangeId, UserRoles
from pytest import fixture, mark, raises
from api.user.models.user import UserTokenData
from api.user.services.auth import get_current_user
from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.utils import get_session
from api.databases.tables.autotrade_table import AutotradeTable
from api.main import app
from pybinbot import AutotradeSettingsSchema

mocked_db_data = AutotradeTable(
    id="autotrade_settings",
    base_order_size=15.0,
    trailing_deviation=0.63,
    stop_loss=0.0,
    fiat="USDC",
    telegram_signals=True,
    close_condition=CloseConditions.timestamp,
    autotrade=True,
    updated_at=1732388868477.8518,
    trailing=True,
    trailing_profit=2.3,
    take_profit=2.3,
    max_request=500,
    max_active_autotrade_bots=1,
    max_margin_per_ladder_pct=0.25,
)


def override_get_current_user():
    return UserTokenData(
        email="test@example.com", role=UserRoles.admin, expires_in=1732388868477
    )


@fixture()
def client() -> Generator[TestClient, None, None]:
    session_mock = MagicMock()
    session_mock.exec.return_value.first.return_value = mocked_db_data
    session_mock.get.return_value = mocked_db_data
    session_mock.add.return_value = MagicMock(return_value=None)
    session_mock.commit.return_value = MagicMock(return_value=None)
    # Store the original override
    original_override = app.dependency_overrides.get(get_session)
    app.dependency_overrides[get_current_user] = override_get_current_user
    # Set the mock for this test
    app.dependency_overrides[get_session] = lambda: session_mock
    client = TestClient(app)
    yield client
    # Restore the original override (the conftest one)
    if original_override is not None:
        app.dependency_overrides[get_session] = original_override
    else:
        app.dependency_overrides.pop(get_session, None)


def test_get_autotrade_settings(client: TestClient) -> None:
    r = client.get("/autotrade-settings/bots")
    assert r.status_code == 200
    result = r.json()
    assert result["data"] == mocked_db_data.model_dump()


def test_edit_autotrade_settings(client: TestClient) -> None:
    r = client.put(
        "/autotrade-settings/bots",
        json={
            "base_order_size": 15.0,
            "trailing_deviation": 0.63,
            "stop_loss": 0.0,
            "fiat": "USDC",
            "telegram_signals": True,
            "close_condition": "timestamp",
            "autotrade": True,
            "trailing": True,
            "trailing_profit": 2.3,
            "take_profit": 2.3,
            "max_request": 500,
            "max_active_autotrade_bots": 1,
        },
    )
    assert r.status_code == 200
    result = r.json()
    assert result == {
        "message": "Successfully updated settings",
    }


def test_edit_autotrade_settings_preserves_unsent_database_values() -> None:
    settings = AutotradeTable(
        id="autotrade_settings",
        base_order_size=15.0,
        exchange_id=ExchangeId.KUCOIN,
        fiat="EUR",
        telegram_signals=False,
        max_request=500,
    )
    session_mock = MagicMock()
    session_mock.get.return_value = settings

    AutotradeCrud(session=session_mock).edit_settings(
        AutotradeSettingsSchema(base_order_size=25.0)
    )

    assert settings.base_order_size == 25.0
    assert settings.telegram_signals is False
    assert settings.max_request == 500

    assert settings.exchange_id == ExchangeId.KUCOIN
    assert settings.fiat == "EUR"


@mark.parametrize("saved_fiat, sent", [("USDT", {}), ("USDC", {"fiat": "USDT"})])
def test_hyperliquid_needs_usdc(saved_fiat: str, sent: dict) -> None:
    session = MagicMock()
    session.get.return_value = AutotradeTable(
        id="autotrade_settings", exchange_id=ExchangeId.KUCOIN, fiat=saved_fiat
    )

    with raises(BinbotErrors, match="trades in USDC"):
        AutotradeCrud(session=session).edit_settings(
            AutotradeSettingsSchema(exchange_id=ExchangeId.HYPERLIQUID, **sent)
        )

    assert session.get.return_value.exchange_id == ExchangeId.KUCOIN
    session.commit.assert_not_called()


def test_the_fiat_cannot_leave_usdc_while_on_hyperliquid() -> None:
    session = MagicMock()
    session.get.return_value = AutotradeTable(
        id="autotrade_settings", exchange_id=ExchangeId.HYPERLIQUID, fiat="USDC"
    )

    with raises(BinbotErrors, match="trades in USDC"):
        AutotradeCrud(session=session).edit_settings(
            AutotradeSettingsSchema(fiat="USDT")
        )


def test_switching_to_hyperliquid_and_usdc_together_is_saved() -> None:
    session = MagicMock()
    session.get.return_value = AutotradeTable(
        id="autotrade_settings", exchange_id=ExchangeId.KUCOIN, fiat="USDT"
    )
    session.exec.return_value.all.return_value = []

    with patch("api.databases.crud.autotrade_crud.check_exchange_credentials"):
        saved = AutotradeCrud(session=session).edit_settings(
            AutotradeSettingsSchema(exchange_id=ExchangeId.HYPERLIQUID, fiat="USDC")
        )

    assert (saved.exchange_id, saved.fiat) == (ExchangeId.HYPERLIQUID, "USDC")
    session.commit.assert_called_once()


def test_switching_to_an_exchange_binbot_cannot_trade_is_refused(
    client: TestClient,
) -> None:
    r = client.put("/autotrade-settings/bots", json={"exchange_id": "okx"})

    assert r.status_code == 422
    assert "not supported yet" in r.json()["message"]
    assert mocked_db_data.exchange_id == ExchangeId.KUCOIN


def test_saving_a_fiat_outside_fiat_currency_is_refused(client: TestClient) -> None:
    """The settings request uses pybinbot's FiatCurrency enum."""
    r = client.put("/autotrade-settings/bots", json={"fiat": "EUR"})

    assert r.status_code == 422
    assert mocked_db_data.fiat == "USDC"


@mark.parametrize(
    "update",
    [{}, {"exchange_id": "kucoin"}],
)
def test_supported_new_values_are_accepted(update: dict) -> None:
    AutotradeCrud.validate_new_values(update)


@mark.parametrize(
    "update",
    [{"exchange_id": "okx"}, {"exchange_id": "binance"}],
)
def test_unsupported_new_values_are_refused(update: dict) -> None:
    with raises(BinbotErrors):
        AutotradeCrud.validate_new_values(update)


def settings_session(stored: ExchangeId, open_bots: list, open_ladders: list):
    session = MagicMock()
    session.get.return_value = AutotradeTable(
        id="autotrade_settings", exchange_id=stored, fiat="USDT"
    )
    session.exec.side_effect = [
        MagicMock(all=MagicMock(return_value=open_bots)),
        MagicMock(all=MagicMock(return_value=open_ladders)),
    ]
    return session


@mark.parametrize("open_bots,open_ladders", [(["bot-1"], []), ([], ["ladder-1"])])
def test_exchange_change_is_refused_while_positions_are_open(
    open_bots: list, open_ladders: list
) -> None:
    """Open positions on the old exchange would lose their stops and fill
    reconciliation."""
    session = settings_session(ExchangeId.BINANCE, open_bots, open_ladders)

    with raises(BinbotErrors, match="Cannot change the exchange"):
        AutotradeCrud(session=session).edit_settings(
            AutotradeSettingsSchema(exchange_id=ExchangeId.KUCOIN)
        )

    assert session.get.return_value.exchange_id == ExchangeId.BINANCE
    session.commit.assert_not_called()


def test_exchange_change_is_saved_when_nothing_is_open() -> None:
    session = settings_session(ExchangeId.BINANCE, [], [])

    AutotradeCrud(session=session).edit_settings(
        AutotradeSettingsSchema(exchange_id=ExchangeId.KUCOIN)
    )

    assert session.get.return_value.exchange_id == ExchangeId.KUCOIN


def test_saving_the_same_exchange_does_not_check_positions() -> None:
    session = settings_session(ExchangeId.KUCOIN, ["bot-1"], [])

    AutotradeCrud(session=session).edit_settings(
        AutotradeSettingsSchema(exchange_id=ExchangeId.KUCOIN, base_order_size=20)
    )

    session.exec.assert_not_called()
    assert session.get.return_value.base_order_size == 20


@mark.parametrize(
    "configured, refused", [(ExchangeId.KUCOIN, False), (ExchangeId.HYPERLIQUID, True)]
)
def test_a_saved_bot_trades_only_on_its_own_exchange(
    configured: ExchangeId, refused: bool
) -> None:
    session = MagicMock()
    session.exec.return_value.first.return_value = AutotradeTable(
        id="autotrade_settings", exchange_id=configured
    )

    mismatch = AutotradeCrud(session=session).venue_mismatch(ExchangeId.KUCOIN)

    assert (mismatch is not None) is refused


def test_the_open_position_check_and_commit_hold_the_submission_lock() -> None:
    """Otherwise an entry can open between the check and the commit."""
    events: list[str] = []
    session = MagicMock()
    session.get.return_value = AutotradeTable(
        id="autotrade_settings", exchange_id=ExchangeId.KUCOIN, fiat="USDC"
    )

    def no_open_rows() -> list:
        events.append("check")
        return []

    session.exec.return_value.all.side_effect = no_open_rows
    session.commit.side_effect = lambda: events.append("commit")

    @contextmanager
    def lock(_session):
        events.append("lock")
        yield
        events.append("unlock")

    with (
        patch("api.databases.crud.autotrade_crud.submission_lock", lock),
        patch(
            "api.databases.crud.autotrade_crud.check_exchange_credentials",
            side_effect=lambda _: events.append("credentials"),
        ),
    ):
        AutotradeCrud(session=session).edit_settings(
            AutotradeSettingsSchema(exchange_id=ExchangeId.HYPERLIQUID)
        )

    assert events == ["credentials", "lock", "check", "check", "commit", "unlock"]
