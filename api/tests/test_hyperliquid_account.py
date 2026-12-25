"""Hyperliquid credentials: the account check, the startup report, the
exchange switch and the API wallet expiry alert."""

from unittest.mock import MagicMock, patch

import pytest
from pybinbot import (
    AutotradeSettingsSchema,
    BinbotErrors,
    ExchangeId,
    HyperliquidAccountErrors,
)

from api.databases.api_db import ApiDb
from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.tables.autotrade_table import AutotradeTable
from api.exchange_apis.hyperliquid.account import (
    DAY_MS,
    alert_api_wallet_expiry,
    api_wallet_expiry_message,
    check_exchange_credentials,
)
from api.tools.config import Config

NOW = 1_800_000_000_000
ACCOUNT_MODULE = "api.exchange_apis.hyperliquid.account"


@pytest.mark.parametrize("days", [20, 15, 13, 4])
def test_no_warning_outside_the_warning_days(days: int) -> None:
    assert api_wallet_expiry_message(NOW + days * DAY_MS + 1, NOW) is None


@pytest.mark.parametrize("days", [14, 3, 2, 1, 0])
def test_warning_two_weeks_ahead_and_daily_from_three_days(days: int) -> None:
    message = api_wallet_expiry_message(NOW + days * DAY_MS + 1, NOW)

    assert message is not None
    assert f"expires in {days} days" in message
    assert "HYPERLIQUID_API_PRIVATE_KEY" in message


def test_expired_and_unlisted_wallets_are_reported_every_day() -> None:
    assert "has expired" in (api_wallet_expiry_message(NOW - 1, NOW) or "")
    assert "not approved" in (api_wallet_expiry_message(None, NOW) or "")


def test_config_reads_the_hyperliquid_variables(monkeypatch) -> None:
    monkeypatch.setenv("HYPERLIQUID_WALLET", "0xmain")
    monkeypatch.setenv("HYPERLIQUID_API_PRIVATE_KEY", "0xkey")
    config = Config()

    assert config.hyperliquid_account_address == "0xmain"
    assert config.hyperliquid_api_private_key == "0xkey"


def test_alert_does_nothing_without_hyperliquid_credentials(monkeypatch) -> None:
    monkeypatch.setenv("HYPERLIQUID_WALLET", "")
    with (
        patch(f"{ACCOUNT_MODULE}.hyperliquid_futures") as client,
        patch(f"{ACCOUNT_MODULE}.TelegramDelivery") as telegram,
    ):
        alert_api_wallet_expiry()

    client.assert_not_called()
    telegram.assert_not_called()


def test_alert_sends_the_warning_on_telegram(monkeypatch) -> None:
    monkeypatch.setenv("HYPERLIQUID_WALLET", "0xmain")
    monkeypatch.setenv("HYPERLIQUID_API_PRIVATE_KEY", "0xkey")
    client = MagicMock()
    client.api_wallet_valid_until.return_value = NOW + 2 * DAY_MS + 1
    with (
        patch(f"{ACCOUNT_MODULE}.hyperliquid_futures", return_value=client),
        patch(f"{ACCOUNT_MODULE}.time", return_value=NOW / 1000),
        patch(f"{ACCOUNT_MODULE}.TelegramDelivery") as telegram,
    ):
        alert_api_wallet_expiry()

    telegram.return_value.send_once.assert_called_once()
    assert "expires in 2 days" in telegram.return_value.send_once.call_args.args[0]


def test_only_hyperliquid_has_an_account_check() -> None:
    with patch(f"{ACCOUNT_MODULE}.hyperliquid_futures") as client:
        check_exchange_credentials(ExchangeId.KUCOIN)
        check_exchange_credentials("hyperliquid")

    client.assert_called_once()
    client.return_value.verify_account.assert_called_once()


def settings_session() -> MagicMock:
    session = MagicMock()
    session.get.return_value = AutotradeTable(
        id="autotrade_settings", exchange_id=ExchangeId.KUCOIN, fiat="USDC"
    )
    session.exec.return_value.all.return_value = []
    return session


def test_switching_to_hyperliquid_with_bad_credentials_is_refused() -> None:
    """Hyperliquid is not an autotrade exchange yet; when it is, a switch
    with an unapproved API wallet must not be saved."""
    session = settings_session()
    with (
        patch(
            "api.databases.crud.autotrade_crud.AUTOTRADE_EXCHANGES",
            (ExchangeId.KUCOIN, ExchangeId.HYPERLIQUID),
        ),
        patch(
            "api.databases.crud.autotrade_crud.check_exchange_credentials",
            side_effect=HyperliquidAccountErrors("not approved"),
        ),
        pytest.raises(BinbotErrors, match="Cannot switch to hyperliquid"),
    ):
        AutotradeCrud(session=session).edit_settings(
            AutotradeSettingsSchema(exchange_id=ExchangeId.HYPERLIQUID)
        )

    assert session.get.return_value.exchange_id == ExchangeId.KUCOIN
    session.commit.assert_not_called()


def test_startup_reports_bad_credentials_without_stopping(caplog) -> None:
    api_db = object.__new__(ApiDb)
    api_db.session = MagicMock()
    api_db.session.exec.return_value.first.return_value = AutotradeTable(
        exchange_id=ExchangeId.HYPERLIQUID
    )
    with patch(
        "api.databases.api_db.check_exchange_credentials",
        side_effect=HyperliquidAccountErrors("not approved"),
    ):
        api_db.report_exchange_credentials()

    assert "cannot trade with the configured credentials" in caplog.text
