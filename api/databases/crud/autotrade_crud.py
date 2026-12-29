import logging
from api.databases.tables.autotrade_table import (
    AutotradeTable,
    PaperAutotradeTable,
    SettingsDocument,
)
from api.databases.tables.bot_table import BotTable
from api.databases.tables.grid_ladder_table import GridLadderTable
from api.databases.utils import get_db_session
from api.exchange_apis.hyperliquid.account import check_exchange_credentials
from api.tools.config import ConfigurationError
from api.tools.utils import submission_lock
from contextlib import nullcontext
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

# Exchanges that binbot can trade on. OKX symbols are ingested, but its deals
# are not finished and the settings column's database enum does not have it.
AUTOTRADE_EXCHANGES = (ExchangeId.KUCOIN, ExchangeId.HYPERLIQUID)
OPEN_BOT_STATUSES = (Status.active, Status.pending)
OPEN_LADDER_STATUSES = (
    GridLadderStatus.pending,
    GridLadderStatus.active,
    GridLadderStatus.closing,
)


class AutotradeCrudBase[Settings: SettingsDocument]:
    """
    Database operations for one autotrade settings table.

    AutotradeCrud reads the live settings, PaperAutotradeCrud the paper
    trading settings. Each subclass names its table and the exchanges its
    bots can trade on.
    """

    settings_table: type[Settings]
    supported_exchanges: tuple[ExchangeId, ...]

    def __init__(
        self,
        # Some instances of AutotradeSettingsController are used outside of the FastAPI context
        # this is designed this way for reusability
        session: Session | None = None,
        document_id: AutotradeSettingsDocument = AutotradeSettingsDocument.settings,
    ):
        self.document_id = document_id
        self._external_session = session

    def get_settings(self) -> Settings:
        statement = select(self.settings_table).where(
            self.settings_table.id == self.document_id
        )

        with get_db_session(self._external_session) as s:
            results = s.exec(statement)
            # Should always return one result
            settings = results.first()
            assert settings is not None, (
                f"No autotrade settings found for id {self.document_id}"
            )
            s.expunge(settings)
            return settings

    @classmethod
    def validate_new_values(cls, update_data: dict) -> None:
        """Refuse an exchange that these bots cannot trade on. Only values
        that the request sets are checked. The fiat needs no check here:
        AutotradeSettingsSchema only accepts a FiatCurrency.
        """
        if (
            "exchange_id" in update_data
            and ExchangeId(update_data["exchange_id"]) not in cls.supported_exchanges
        ):
            raise BinbotErrors(
                f"Autotrade on {ExchangeId(update_data['exchange_id']).value} is not "
                "supported yet; use one of "
                f"{', '.join(exchange.value for exchange in cls.supported_exchanges)}"
            )

    def edit_settings(self, data: AutotradeSettingsSchema) -> Settings:
        """
        Edit autotrade settings based on document_id.
        """
        settings_data = self.settings_table.model_validate(data)
        update_data = data.model_dump(include=data.model_fields_set)
        self.validate_new_values(update_data)
        with get_db_session(self._external_session) as s:
            settings = s.get(self.settings_table, settings_data.id)

            assert settings is not None, (
                f"No autotrade settings found for id {self.document_id}"
            )
            if update_data.keys() & {"exchange_id", "fiat"}:
                self.check_settlement_currency(
                    ExchangeId(update_data.get("exchange_id", settings.exchange_id)),
                    update_data.get("fiat", settings.fiat),
                )
            switching = "exchange_id" in update_data and ExchangeId(
                update_data["exchange_id"]
            ) != ExchangeId(settings.exchange_id)
            if switching:
                # A slow exchange request: made before the lock is taken.
                self.check_credentials(ExchangeId(update_data["exchange_id"]))
            # No entry can be submitted between the check and the commit.
            with submission_lock(s) if switching else nullcontext():
                if switching:
                    self.check_no_open_positions(s)
                    logging.info(
                        "Exchange change from %s to %s",
                        ExchangeId(settings.exchange_id).value,
                        ExchangeId(update_data["exchange_id"]).value,
                    )
                settings.sqlmodel_update(update_data)
                s.add(settings)
                s.commit()
            s.refresh(settings)
            s.expunge(settings)
            return settings

    @staticmethod
    def check_settlement_currency(exchange_id: ExchangeId, fiat: str) -> None:
        """Hyperliquid margin and funds are USDC only, so no bot could be
        funded or sized with another fiat."""
        if exchange_id == ExchangeId.HYPERLIQUID and fiat != FiatCurrency.USDC:
            raise BinbotErrors("Hyperliquid trades in USDC; set the fiat to USDC")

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

    def venue_mismatch(self, bot_exchange_id: ExchangeId) -> str | None:
        """Why a bot cannot trade now: it was created for another exchange.

        Its pair, orders and position belong to that exchange, and binbot
        connects only to the configured one.
        """
        configured = ExchangeId(self.get_settings().exchange_id)
        if ExchangeId(bot_exchange_id) == configured:
            return None
        return (
            f"This bot was created for {ExchangeId(bot_exchange_id).display_name}, "
            f"but the exchange is now {configured.display_name}. Create a new bot, "
            "or switch the exchange back."
        )

    def get_fiat(self):
        data = self.get_settings()
        return data.fiat


class AutotradeCrud(AutotradeCrudBase[AutotradeTable]):
    """
    Database operations for the live autotrade settings
    """

    settings_table = AutotradeTable
    supported_exchanges = AUTOTRADE_EXCHANGES


class PaperAutotradeCrud(AutotradeCrudBase[PaperAutotradeTable]):
    """
    Database operations for the paper trading autotrade settings.

    Paper bots trade Hyperliquid futures against a simulated exchange, so
    Hyperliquid is the only exchange; its row is created with it, and so
    the exchange never changes.
    """

    settings_table = PaperAutotradeTable
    supported_exchanges = (ExchangeId.HYPERLIQUID,)
