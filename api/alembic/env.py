from alembic import context
from api.databases.utils import engine
from sqlmodel import SQLModel

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
# Commented out to avoid logging configuration issues
# if config.config_file_name is not None:
#     fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
# from myapp import mymodel
# target_metadata = mymodel.Base.metadata

# Import all models to populate SQLModel metadata
from api.databases.tables.autotrade_table import AutotradeTable  # noqa
from api.databases.tables.deal_table import DealTable  # noqa
from api.databases.tables.order_table import ExchangeOrderTable  # noqa
from api.databases.tables.user_table import UserTable  # noqa
from api.databases.tables.bot_table import BotTable  # noqa

from api.databases.tables.account_balances import (  # noqa
    BalancesTable,
    ConsolidatedBalancesTable,
)

from api.databases.tables.cvd_table import CvdBucketTable, CvdMinuteTable  # noqa
from api.databases.tables.weekly_report_table import WeeklyReportTable  # noqa

target_metadata = SQLModel.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    # Use the existing engine from databases.utils instead of creating a new one
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
