import logging
from datetime import timedelta
from api.databases.tables.inquiry_table import InquiryTable
from api.databases.symbols_etl import SymbolDataEtl
from api.databases.tables.autotrade_table import AutotradeTable
from api.databases.tables.deal_table import DealTable
from api.databases.tables.market_breadth_table import MarketBreadthTable
from api.databases.tables.order_table import ExchangeOrderTable
from api.databases.tables.user_table import UserTable
from api.databases.tables.bot_table import BotTable
from sqlmodel import Session, select, text
from pybinbot import (
    ExchangeId,
    HyperliquidErrors,
    Status,
    OrderStatus,
    QuoteAssets,
    Position,
    DealType,
    UserRoles,
)
from pybinbot.shared.enums import AutotradeSettingsDocument
from alembic import command
from alembic.script import ScriptDirectory
from alembic.config import Config
from api.databases.utils import engine
from api.account.controller import ConsolidatedAccounts
from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.tables.account_balances import ConsolidatedBalancesTable
from api.databases.crud.symbols_crud import SymbolsCrud
from api.tools.config import Config as AppConfig, ConfigurationError
from api.exchange_apis.hyperliquid.account import check_exchange_credentials
from api.tools.utils import utc_now


class ApiDb:
    """
    Initialization data for API SQL database
    """

    def __init__(self):
        self.session = Session(engine)
        self.config = AppConfig()
        pass

    def close(self):
        self.session.close()

    def init_db(self):
        try:
            self.run_migrations()
            self.init_users()
            self.init_autotrade_settings()
            self.report_exchange_credentials()
            self.create_dummy_bot()
            self.init_symbols()
            # Depends on autotrade settings
            self.init_balances()
            self.init_inquiries()
            self.init_market_breadth()

            logging.info("Finishing db operations")
        finally:
            self.close()

    def init_market_breadth(self):
        """
        Seed a placeholder market_breadth row on a fresh install so the
        dashboard has something to render before the first cron tick. Skips
        if any row already exists.
        """
        existing = self.session.exec(select(MarketBreadthTable).limit(1)).first()
        if existing:
            return

        autotrade = self.session.exec(
            select(AutotradeTable).where(
                AutotradeTable.id == AutotradeSettingsDocument.settings
            )
        ).first()
        source = (
            ExchangeId(autotrade.exchange_id).value
            if autotrade
            else ExchangeId.KUCOIN.value
        )
        now = utc_now().replace(microsecond=0) - timedelta(minutes=30)
        seed = MarketBreadthTable(
            timestamp=now,
            source=source,
            advancers=0,
            decliners=0,
            adp=0.0,
            avg_gain=0.0,
            avg_loss=0.0,
            total_volume=0.0,
            strength_index=0.0,
        )
        self.session.add(seed)
        self.session.commit()
        logging.info("Seeded initial market_breadth row for %s", source)

    def run_migrations(self):
        """
        Run alembic migrations to upgrade database schema.
        """
        logging.info("Running alembic migrations")
        try:
            alembic_cfg = Config("alembic.ini")
            script_dir = ScriptDirectory.from_config(alembic_cfg)
            heads = script_dir.get_heads()

            if not heads:
                logging.warning(
                    "No Alembic heads found; skipping migration step because there is nothing to apply."
                )
                return

            versions: list[str] = []

            try:
                with engine.connect() as conn:
                    result = conn.execute(
                        text("SELECT version_num FROM alembic_version")
                    )
                    versions = [row[0] for row in result]
            except Exception as inspect_exc:
                # Alembic can still upgrade from base when no version row exists yet.
                logging.info(
                    "Unable to inspect alembic_version table (maybe it does not exist yet): %s",
                    inspect_exc,
                )
                versions = []

            if set(versions) == set(heads):
                logging.info(
                    "Database already at Alembic heads %s; skipping migration run.",
                    heads,
                )
                return

            logging.info(
                "Upgrading database from revisions %s to heads %s.",
                versions or ["base"],
                heads,
            )
            command.upgrade(alembic_cfg, "heads")
            logging.info("Alembic migrations completed successfully")
        except Exception as exc:
            logging.error(f"Alembic migrations failed: {exc}", exc_info=True)
            raise

    def init_autotrade_settings(self) -> None:
        """Create the production settings document on a fresh database."""
        statement = select(AutotradeTable).where(
            AutotradeTable.id == AutotradeSettingsDocument.settings
        )
        existing = self.session.exec(statement).first()
        if existing:
            logging.info(
                "Preserving autotrade settings: exchange=%s fiat=%s",
                existing.exchange_id,
                existing.fiat,
            )
            return

        settings = AutotradeTable()
        self.session.add(settings)
        self.session.commit()
        logging.info(
            "Created initial autotrade settings: exchange=%s fiat=%s autotrade=%s",
            settings.exchange_id,
            settings.fiat,
            settings.autotrade,
        )

    def report_exchange_credentials(self) -> None:
        """Report at startup when the autotrade exchange cannot trade.

        A failure is logged, not raised: the rest of the startup (symbols,
        balances) must still run. The Hyperliquid client checks the account
        again before its first order, so it never trades with bad credentials.
        """
        settings = AutotradeCrud(self.session).get_settings()
        try:
            check_exchange_credentials(settings.exchange_id)
        except (HyperliquidErrors, ConfigurationError) as error:
            logging.error(
                "Autotrade exchange %s cannot trade with the configured "
                "credentials: %s",
                ExchangeId(settings.exchange_id).value,
                error,
            )

    def init_users(self):
        """
        Dummy data for testing users table
        """
        username = self.config.user
        email = self.config.email
        password = self.config.password
        role = self.config.role

        statement = select(UserTable).where(UserTable.username == username)
        results = self.session.exec(statement)
        if not results.first():
            user_data = UserTable(
                username=username,
                password=password,
                email=email,
                role=UserRoles(role),
                full_name="Admin",
            )
            self.session.add(user_data)

        service_username = self.config.service_user
        service_email = self.config.service_email
        service_password = self.config.service_password
        service_role = self.config.service_role

        result = self.session.exec(
            select(UserTable).where(UserTable.username == service_username)
        )
        if not result.first():
            service_user_data = UserTable(
                username=service_username,
                password=service_password,
                email=service_email,
                role=UserRoles(service_role),
                full_name="Service User",
            )
            self.session.add(service_user_data)

        self.session.commit()
        return

    def create_dummy_bot(self):
        """
        Dummy data for testing and initializing
        newborn DB
        """
        statement = select(BotTable)
        results = self.session.exec(statement)
        if results.first():
            return
        self.session.close()
        settings = AutotradeCrud(self.session).get_settings()
        pair = f"BTC{settings.fiat}"
        base_order = ExchangeOrderTable(
            order_id="123",
            order_type="market",
            time_in_force="GTC",
            timestamp=0,
            order_side="buy",
            pair=pair,
            qty=0.000123,
            status=OrderStatus.FILLED,
            price=1.222,
            deal_type=DealType.base_order,
        )
        take_profit_order = ExchangeOrderTable(
            order_id="456",
            order_type="limit",
            time_in_force="GTC",
            timestamp=0,
            order_side="sell",
            pair=pair,
            qty=0.000123,
            status=OrderStatus.FILLED,
            price=1.222,
            deal_type=DealType.take_profit,
        )
        deal = DealTable(
            opening_price=1.7777,
            opening_qty=12,
            opening_timestamp=0,
            current_price=0,
            take_profit_price=0.02333,
            trailing_stop_loss_price=0,
            trailing_profit_price=0,
            stop_loss_price=0,
            margin_loan_id=0,
            margin_repay_id=0,
            closing_timestamp=0,
            closing_price=0,
            closing_qty=0,
        )
        bot = BotTable(
            pair=pair,
            fiat=settings.fiat,
            quote_asset=QuoteAssets(settings.fiat),
            fiat_order_size=15,
            deal=deal,
            cooldown=0,
            logs=["Bot created"],
            mode="manual",
            name="Dummy bot",
            orders=[base_order, take_profit_order],
            status=Status.inactive,
            stop_loss=0,
            take_profit=2.3,
            trailing=True,
            trailing_deviation=0.63,
            trailing_profit=2.3,
            position=Position.long,
        )

        self.session.add(bot)
        self.session.commit()
        self.session.refresh(bot)
        return bot

    def init_symbols(self):
        """Ingest only when the configured exchange has no registered symbols."""
        if not SymbolsCrud().get_all():
            SymbolDataEtl().etl_symbols_ingestion()

    def init_balances(self):
        if self.session.exec(select(ConsolidatedBalancesTable).limit(1)).first():
            return
        ConsolidatedAccounts(session=self.session).store_balance()

    def init_inquiries(self):
        statement = select(InquiryTable)
        results = self.session.exec(statement)
        if not results.first():
            # No inquiries, create a dummy one
            inquiry = InquiryTable(
                full_name="John Doe",
                email="example@gmail.com",
                phone="+1234567890",
                organisation="Example Inc",
                reason="How to use the API?",
                message="I want to know how to use the API",
            )
            self.session.add(inquiry)
            self.session.commit()
            self.session.refresh(inquiry)
            logging.info(f"Created dummy inquiry with id {inquiry.id}")
        pass
