from api.databases.tables.autotrade_table import (
    AutotradeTable,
    SettingsDocument,
)
from api.databases.tables.bot_table import BotTable
from api.databases.tables.grid_ladder_table import GridLadderTable
from api.databases.utils import get_db_session
from api.exchange_apis.hyperliquid.account import check_exchange_credentials
from api.tools.config import ConfigurationError
from sqlmodel import Session, col, select
from pybinbot import (
    AutotradeSettingsSchema,
    AutotradeSettingsDocument,
    BinbotErrors,
    ExchangeId,
    FiatCurrency,
    GridLadderStatus,
    HyperliquidErrors,
    Status,
)

# Exchanges that binbot can trade on. Hyperliquid and OKX symbols are ingested,
# but their deals, streaming and account code are not finished, and the
# settings column's database enum does not have them yet. Add an exchange
# here, with that enum migration, in the phase that enables its trading.
AUTOTRADE_EXCHANGES = (ExchangeId.KUCOIN,)
OPEN_BOT_STATUSES = (Status.active, Status.pending)
OPEN_LADDER_STATUSES = (
    GridLadderStatus.pending,
    GridLadderStatus.active,
    GridLadderStatus.closing,
)


class AutotradeCrud:
    """
    Database operations for Autotrade settings
    """

    def __init__(
        self,
        # Some instances of AutotradeSettingsController are used outside of the FastAPI context
        # this is designed this way for reusability
        session: Session | None = None,
        document_id: AutotradeSettingsDocument = AutotradeSettingsDocument.settings,
    ):
        self.document_id = document_id
        self._external_session = session

    def get_settings(self) -> AutotradeTable:
        statement = select(AutotradeTable).where(AutotradeTable.id == self.document_id)

        with get_db_session(self._external_session) as s:
            results = s.exec(statement)
            # Should always return one result
            settings = results.first()
            assert settings is not None, (
                f"No autotrade settings found for id {self.document_id}"
            )
            s.expunge(settings)
            return settings

    @staticmethod
    def validate_new_values(update_data: dict) -> None:
        """Refuse a fiat outside FiatCurrency and an exchange that binbot
        cannot trade on. Only values that the request sets are checked.

        pybinbot 2.6.7 makes AutotradeSettingsSchema.fiat a FiatCurrency, so
        the request model refuses another fiat first; pybinbot 2.6.6 accepts
        any string. Remove the fiat check once binbot requires 2.6.7.
        """
        if "fiat" in update_data and update_data["fiat"] not in {
            currency.value for currency in FiatCurrency
        }:
            raise BinbotErrors(
                f"Fiat {update_data['fiat']!r} is not supported; use one of "
                f"{', '.join(currency.value for currency in FiatCurrency)}"
            )
        if (
            "exchange_id" in update_data
            and ExchangeId(update_data["exchange_id"]) not in AUTOTRADE_EXCHANGES
        ):
            raise BinbotErrors(
                f"Autotrade on {ExchangeId(update_data['exchange_id']).value} is not "
                "supported yet; use one of "
                f"{', '.join(exchange.value for exchange in AUTOTRADE_EXCHANGES)}"
            )

    def edit_settings(self, data: AutotradeSettingsSchema) -> SettingsDocument:
        """
        Edit autotrade settings based on document_id.
        """
        settings_data = AutotradeTable.model_validate(data)
        update_data = data.model_dump(include=data.model_fields_set)
        self.validate_new_values(update_data)
        with get_db_session(self._external_session) as s:
            settings = s.get(AutotradeTable, settings_data.id)

            assert settings is not None, (
                f"No autotrade settings found for id {self.document_id}"
            )
            if "exchange_id" in update_data and ExchangeId(
                update_data["exchange_id"]
            ) != ExchangeId(settings.exchange_id):
                self.check_no_open_positions(s)
                self.check_credentials(ExchangeId(update_data["exchange_id"]))
            settings.sqlmodel_update(update_data)
            s.add(settings)
            s.commit()
            s.refresh(settings)
            s.expunge(settings)
            return settings

    @staticmethod
    def check_no_open_positions(session: Session) -> None:
        """Refuse an exchange change while bots or grid ladders are open.

        Deal code, streaming and the exchange clients follow the configured
        exchange. An open position on the old exchange would lose its stop
        loss, take profit and fill reconciliation, so close it first.
        """
        open_bots = session.exec(
            select(BotTable.id).where(col(BotTable.status).in_(OPEN_BOT_STATUSES))
        ).all()
        open_ladders = session.exec(
            select(GridLadderTable.id).where(
                col(GridLadderTable.status).in_(OPEN_LADDER_STATUSES)
            )
        ).all()
        if open_bots or open_ladders:
            raise BinbotErrors(
                "Cannot change the exchange while positions are open: "
                f"{len(open_bots)} active or pending bots and "
                f"{len(open_ladders)} open grid ladders. Close them first."
            )

    @staticmethod
    def check_credentials(exchange_id: ExchangeId) -> None:
        """Refuse a switch to an exchange whose credentials cannot trade,
        for example an expired Hyperliquid API wallet."""
        try:
            check_exchange_credentials(exchange_id)
        except (HyperliquidErrors, ConfigurationError) as error:
            raise BinbotErrors(
                f"Cannot switch to {exchange_id.value}: its credentials cannot "
                f"trade ({error})"
            ) from error

    def get_fiat(self):
        data = self.get_settings()
        return data.fiat
