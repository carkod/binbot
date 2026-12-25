from typing import Any, cast
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from api.account.controller import ConsolidatedAccounts
from api.account.schemas import ExchangeBalance
from api.databases.tables.autotrade_table import AutotradeTable
from api.tools.config import ConfigurationError
from pybinbot import ExchangeId, HyperliquidErrors


def test_initialization_releases_settings_read_transaction():
    session = MagicMock()
    settings = AutotradeTable(
        exchange_id=ExchangeId.KUCOIN,
        fiat="USDT",
    )

    with patch("api.account.controller.Assets") as assets_class:
        assets_class.return_value.autotrade_settings = settings
        ConsolidatedAccounts(session=session)

    session.rollback.assert_called_once_with()


def test_get_total_deposit_includes_paginated_crypto_and_bank_transfer_entries():
    controller = ConsolidatedAccounts.__new__(ConsolidatedAccounts)
    controller.fiat = "USDT"
    controller.autotrade_settings = AutotradeTable(exchange_id=ExchangeId.KUCOIN)
    controller._historical_rate_cache = {}

    ledger_page = SimpleNamespace(
        total_page=1,
        items=[
            SimpleNamespace(
                currency="EUR",
                amount="100",
                account_type="MAIN",
                biz_type="Fiat Deposit",
                direction="in",
                created_at=1_700_000_000_000,
            ),
            SimpleNamespace(
                currency="EUR",
                amount="50",
                account_type="TRADE",
                biz_type="Transfer in",
                direction="in",
                created_at=1_700_000_000_000,
            ),
        ],
    )
    controller.kucoin_api = MagicMock()
    controller.kucoin_api.get_spot_ledger.return_value = ledger_page
    controller.kucoin_api.get_ui_klines.return_value = [
        [0, "0", "0", "0", "0.8", "0", 0, "0"]
    ]

    assert controller.get_total_deposit() == 125.0

    controller.kucoin_api.get_spot_ledger.assert_called_once_with(
        current_page=1,
        page_size=ConsolidatedAccounts.PAGINATION_PAGE_SIZE,
    )
    controller.kucoin_api.get_ticker_price.assert_not_called()


def _controller(exchange_id: ExchangeId) -> ConsolidatedAccounts:
    controller = ConsolidatedAccounts.__new__(ConsolidatedAccounts)
    controller.config = MagicMock()
    controller.fiat = "USDC"
    controller.autotrade_settings = AutotradeTable(exchange_id=exchange_id, fiat="USDC")
    return controller


def _hyperliquid_client(available: float = 40.0, equity: float = 55.0) -> MagicMock:
    client = MagicMock()
    client.get_balance.return_value = SimpleNamespace(
        available=available, equity=equity
    )
    return client


def test_hyperliquid_balance_reports_its_unified_usdc_balance():
    controller = _controller(ExchangeId.HYPERLIQUID)

    with patch(
        "api.account.controller.hyperliquid_futures",
        return_value=_hyperliquid_client(),
    ):
        balance = controller.get_balance_across_exchanges()

    assert balance.balances == {"USDC": 55.0}
    assert (balance.estimated_total_fiat, balance.fiat_available) == (55.0, 40.0)
    assert balance.fiat_currency == "USDC"
    assert [item.exchange_id for item in balance.exchanges] == [ExchangeId.HYPERLIQUID]


def test_the_trading_balance_reads_only_the_configured_exchange():
    """Grid margin checks call get_balance once per level: a KuCoin check
    must not wait on a Hyperliquid read it does not use."""
    controller = cast(Any, _controller(ExchangeId.KUCOIN))
    controller.get_kucoin_balances_by_type = MagicMock(
        return_value=SimpleNamespace(
            balances={"futures": {"USDC": 30.0}},
            estimated_total_fiat=30.0,
            fiat_available=25.0,
        )
    )
    controller.get_total_deposit = MagicMock(return_value=0.0)

    with patch("api.account.controller.hyperliquid_futures") as hyperliquid:
        balance = controller.get_balance()

    hyperliquid.assert_not_called()
    assert balance.fiat_available == 25.0
    assert balance.exchanges == []


def test_the_balance_lists_hyperliquid_next_to_the_configured_exchange():
    controller = _controller(ExchangeId.KUCOIN)
    configured = ExchangeBalance(
        exchange_id=ExchangeId.KUCOIN,
        estimated_total_fiat=100,
        fiat_available=20,
        fiat_currency="USDT",
    )

    with patch(
        "api.account.controller.hyperliquid_futures",
        return_value=_hyperliquid_client(),
    ):
        exchanges = controller.exchange_balances(configured)

    assert [item.exchange_id for item in exchanges] == [
        ExchangeId.KUCOIN,
        ExchangeId.HYPERLIQUID,
    ]
    assert exchanges[1].estimated_total_fiat == 55.0
    assert exchanges[1].fiat_currency == "USDC"


def test_an_exchange_without_credentials_is_left_out_of_the_balance():
    controller = _controller(ExchangeId.KUCOIN)
    configured = ExchangeBalance(exchange_id=ExchangeId.KUCOIN)

    with patch(
        "api.account.controller.hyperliquid_futures",
        side_effect=ConfigurationError("HYPERLIQUID_WALLET is not set"),
    ):
        exchanges = controller.exchange_balances(configured)

    assert exchanges == [configured]


def test_an_exchange_outage_does_not_hide_the_configured_balance():
    controller = _controller(ExchangeId.KUCOIN)
    configured = ExchangeBalance(exchange_id=ExchangeId.KUCOIN)

    with patch(
        "api.account.controller.hyperliquid_futures",
        side_effect=HyperliquidErrors("down", "user_state", 503),
    ):
        exchanges = controller.exchange_balances(configured)

    assert exchanges == [configured]


@pytest.mark.parametrize("action", ["store_balance", "clean_balance_assets"])
def test_hyperliquid_balance_actions_that_need_deposits_or_fund_moves_raise(action):
    controller = _controller(ExchangeId.HYPERLIQUID)

    with pytest.raises(NotImplementedError):
        getattr(controller, action)()
