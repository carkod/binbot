from unittest.mock import MagicMock, patch

from pybinbot import ExchangeId
from sqlmodel import Session, SQLModel, create_engine

from api.databases.api_db import ApiDb
from api.databases.tables.autotrade_table import AutotradeTable


def test_init_autotrade_settings_creates_document_from_model_defaults():
    session = MagicMock()
    session.exec.return_value.first.return_value = None
    api_db = object.__new__(ApiDb)
    api_db.session = session

    api_db.init_autotrade_settings()

    settings = session.add.call_args.args[0]
    assert isinstance(settings, AutotradeTable)
    assert settings.id == "autotrade_settings"
    assert settings.autotrade is False
    assert settings.fiat == "USDT"
    assert settings.exchange_id == ExchangeId.KUCOIN
    session.commit.assert_called_once_with()


def test_init_autotrade_settings_preserves_existing_document():
    session = MagicMock()
    session.exec.return_value.first.return_value = AutotradeTable(autotrade=True)
    api_db = object.__new__(ApiDb)
    api_db.session = session

    api_db.init_autotrade_settings()

    session.add.assert_not_called()
    session.commit.assert_not_called()


def test_repeated_initialization_preserves_saved_exchange_fiat_and_trading_settings():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        api_db = object.__new__(ApiDb)
        api_db.session = session
        api_db.init_autotrade_settings()
        settings = session.get(AutotradeTable, "autotrade_settings")
        assert settings is not None
        settings.exchange_id = ExchangeId.KUCOIN
        settings.fiat = "EUR"
        settings.base_order_size = 37
        settings.autotrade = True
        session.add(settings)
        session.commit()
        session.refresh(settings)
        saved = settings.model_dump()

        api_db.init_autotrade_settings()
        session.expire_all()

        persisted = session.get(AutotradeTable, "autotrade_settings")
        assert persisted is not None
        assert persisted.model_dump() == saved
    engine.dispose()


def test_initial_symbols_ingestion_uses_non_destructive_ingestion_when_empty():
    api_db = object.__new__(ApiDb)
    with (
        patch("api.databases.api_db.SymbolsCrud") as symbols,
        patch("api.databases.api_db.SymbolDataEtl") as etl,
    ):
        symbols.return_value.get_all.return_value = []

        api_db.init_symbols()

        etl.return_value.etl_symbols_ingestion.assert_called_once_with()


def test_initialization_preserves_existing_exchange_symbols():
    api_db = object.__new__(ApiDb)
    with (
        patch("api.databases.api_db.SymbolsCrud") as symbols,
        patch("api.databases.api_db.SymbolDataEtl") as etl,
    ):
        symbols.return_value.get_all.return_value = [object()]

        api_db.init_symbols()

        etl.assert_not_called()


def test_initial_balance_snapshot_uses_configured_account_controller():
    api_db = object.__new__(ApiDb)
    api_db.session = MagicMock()
    api_db.session.exec.return_value.first.return_value = None
    with patch("api.databases.api_db.ConsolidatedAccounts") as accounts:
        api_db.init_balances()

        accounts.assert_called_once_with(session=api_db.session)
        accounts.return_value.store_balance.assert_called_once_with()
