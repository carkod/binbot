from typing import Any, cast
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlmodel import Session, SQLModel, create_engine

from api.account.controller import ConsolidatedAccounts
from api.account.schemas import BalanceSchema, ExchangeBalance
from api.databases.crud.balances_crud import BalancesCrud
from api.exchange_apis.kucoin.balance import KucoinAccount
from api.portfolio.controller import PortfolioController
from api.databases.tables.autotrade_table import AutotradeTable
from api.tools.config import ConfigurationError
from pybinbot import BinbotErrors, ExchangeId, HyperliquidErrors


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
    account = KucoinAccount.__new__(KucoinAccount)
    account.fiat = "USDT"
    account._historical_rate_cache = {}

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
    account.kucoin_api = MagicMock()
    account.kucoin_api.get_spot_ledger.return_value = ledger_page
    account.kucoin_api.get_ui_klines.return_value = [
        [0, "0", "0", "0", "0.8", "0", 0, "0"]
    ]

    assert account.get_total_deposit() == 125.0

    account.kucoin_api.get_spot_ledger.assert_called_once_with(
        current_page=1,
        page_size=KucoinAccount.PAGINATION_PAGE_SIZE,
    )
    account.kucoin_api.get_ticker_price.assert_not_called()


HYPERLIQUID_CLIENT = "api.exchange_apis.hyperliquid.balance.hyperliquid_futures"


def _controller(exchange_id: ExchangeId) -> ConsolidatedAccounts:
    controller = ConsolidatedAccounts.__new__(ConsolidatedAccounts)
    controller.config = MagicMock()
    controller.fiat = "USDC"
    controller.autotrade_settings = AutotradeTable(exchange_id=exchange_id, fiat="USDC")
    return controller


def _hyperliquid_client(available: float = 40.0, equity: float = 55.0) -> MagicMock:
    client = MagicMock()
    client.account = "0xMe"
    client.call.return_value = []
    client.get_balance.return_value = SimpleNamespace(
        available=available, equity=equity
    )
    return client


def test_hyperliquid_balance_reports_its_unified_usdc_balance():
    controller = _controller(ExchangeId.HYPERLIQUID)

    with patch(
        HYPERLIQUID_CLIENT,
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
    controller.kucoin = MagicMock()
    controller.kucoin.get_balance.return_value = ExchangeBalance(
        exchange_id=ExchangeId.KUCOIN,
        balances={"USDC": 30.0},
        estimated_total_fiat=30.0,
        fiat_available=25.0,
    )
    controller.kucoin.get_total_deposit.return_value = 0.0

    with patch(HYPERLIQUID_CLIENT) as hyperliquid:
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
        HYPERLIQUID_CLIENT,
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
        HYPERLIQUID_CLIENT,
        side_effect=ConfigurationError("HYPERLIQUID_WALLET is not set"),
    ):
        exchanges = controller.exchange_balances(configured)

    assert exchanges == [configured]


def test_an_exchange_outage_does_not_hide_the_configured_balance():
    controller = _controller(ExchangeId.KUCOIN)
    configured = ExchangeBalance(exchange_id=ExchangeId.KUCOIN)

    with patch(
        HYPERLIQUID_CLIENT,
        side_effect=HyperliquidErrors("down", "user_state", 503),
    ):
        exchanges = controller.exchange_balances(configured)

    assert exchanges == [configured]


def _record(time: int, **delta) -> dict:
    return {"time": time, "hash": f"0x{time}", "delta": delta}


def _send(time: int, user: str, destination: str, amount: str, token="USDC") -> dict:
    return _record(
        time,
        type="send",
        user=user,
        destination=destination,
        token=token,
        amount=amount,
    )


def _ledger(client: MagicMock, records: list[dict]) -> None:
    """Answer each ledger read with the records from its start time, at most
    four in one response."""
    client.call.side_effect = lambda method, account, start_time: [
        row for row in records if row["time"] >= start_time
    ][:4]


def test_hyperliquid_stored_balance_is_net_of_deposits_and_withdrawals():
    controller = _controller(ExchangeId.HYPERLIQUID)
    controller.balances_crud = MagicMock()
    client = _hyperliquid_client(equity=55.0)
    first_page = [
        _record(1, type="deposit", usdc="20"),
        _send(2, "0xother", "0xme", "30"),
        # Between the account's own DEX balances: not new money.
        _send(3, "0xme", "0xme", "7"),
        # Another token is not part of the USDC balance.
        _send(4, "0xother", "0xme", "9", token="HYPE"),
    ]
    second_page = [
        _record(5, type="withdraw", usdc="5", fee="1"),
        _send(6, "0xme", "0xother", "3"),
        _record(7, type="accountClassTransfer", usdc="8", toPerp=True),
    ]
    _ledger(client, first_page + second_page)

    with patch(HYPERLIQUID_CLIENT, return_value=client):
        controller.store_balance()

    # 55 equity - (20 + 30 - 5 - 3) added
    controller.balances_crud.create_balance_series.assert_called_once_with(
        {"USDC": 55.0}, 13.0, exchange_id=ExchangeId.HYPERLIQUID
    )


def test_a_deposit_during_the_balance_read_is_counted_in_both_values():
    controller = _controller(ExchangeId.HYPERLIQUID)
    client = _hyperliquid_client()
    records = [_record(1, type="deposit", usdc="100")]
    _ledger(client, records)
    equities = [120.0, 170.0]

    def read_equity(currency):
        equity = equities.pop(0)
        if equities:
            # The deposit lands after the first equity read.
            records.append(_record(2, type="deposit", usdc="50"))
        return SimpleNamespace(available=equity, equity=equity)

    client.get_balance.side_effect = read_equity

    with patch(HYPERLIQUID_CLIENT, return_value=client):
        balance = controller.get_balance()

    assert (balance.estimated_total_fiat, balance.total_deposit) == (170.0, 150.0)


def test_no_snapshot_is_stored_while_funds_keep_moving():
    controller = _controller(ExchangeId.HYPERLIQUID)
    controller.balances_crud = MagicMock()
    client = _hyperliquid_client()
    records = [_record(1, type="deposit", usdc="100")]
    _ledger(client, records)

    def read_equity(currency):
        records.append(_record(len(records) + 1, type="deposit", usdc="1"))
        return SimpleNamespace(available=100.0, equity=100.0)

    client.get_balance.side_effect = read_equity

    with patch(HYPERLIQUID_CLIENT, return_value=client):
        with pytest.raises(BinbotErrors):
            controller.store_balance()

    controller.balances_crud.create_balance_series.assert_not_called()


def test_the_live_benchmark_point_is_net_of_deposits_like_stored_points():
    portfolio = PortfolioController.__new__(PortfolioController)
    portfolio.session = MagicMock()
    portfolio.api = MagicMock()
    portfolio.api.get_ticker_price.return_value = 98_000.0
    portfolio.benchmark_symbol = "BTCUSDC"
    balances = [10.0]

    with patch("api.portfolio.controller.ConsolidatedAccounts") as accounts:
        accounts.return_value.get_balance.return_value = BalanceSchema(
            estimated_total_fiat=110.0, total_deposit=100.0
        )
        portfolio._append_live_benchmark_point([10.0], [97_000.0], [1], balances)

    assert balances == [10.0, 10.0]


def test_the_balance_series_of_each_exchange_is_separate():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)

    with Session(engine) as session:
        crud = BalancesCrud(session=session)
        with patch(
            "api.databases.crud.balances_crud.timestamp", side_effect=[1_000, 2_000]
        ):
            crud.create_balance_series(
                {"USDT": 200.0}, 200.0, exchange_id=ExchangeId.KUCOIN
            )
            crud.create_balance_series(
                {"USDC": 20.0}, 20.0, exchange_id=ExchangeId.HYPERLIQUID
            )

        series = crud.query_balance_series(exchange_id=ExchangeId.HYPERLIQUID)

        assert [item.estimated_total_fiat for item in series] == [20.0]


def test_a_hyperliquid_balance_series_stores_each_asset():
    series = BalancesCrud(session=MagicMock()).create_balance_series(
        {"USDC": 55.0}, 13.0, exchange_id=ExchangeId.HYPERLIQUID
    )

    assert [(item.asset, item.quantity) for item in series.balances] == [("USDC", 55.0)]


def test_moving_funds_on_hyperliquid_raises():
    controller = _controller(ExchangeId.HYPERLIQUID)

    with pytest.raises(NotImplementedError):
        controller.clean_balance_assets()
