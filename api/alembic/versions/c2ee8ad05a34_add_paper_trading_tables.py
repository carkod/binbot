"""Add the paper trading tables: paper_bot, paper_deal, paper_order and
paper_autotrade.

Paper bots run the same deal code as live bots against a simulated exchange.
They have their own tables, with the same columns as bot, deal and
exchange_order, so a paper row can never be read as a live one. paper_bot has
no recovery_mode_id (paper bots never open recovery bots) and paper_deal adds
total_funding.

The columns reuse the Postgres enum types of the live tables; no new type is
made. paper_autotrade gets one settings row, copied from the live settings
when they exist, on Hyperliquid with USDC and with autotrade off.

The upgrade can replay against a schema that has some or all of these tables,
indexes, constraints and the settings row: it creates only what is missing.
An existing paper table also gets its missing columns and foreign keys, and
empty values in its required columns are filled where a neutral value exists.

Revision ID: c2ee8ad05a34
Revises: a4c8e2f6b1d9
"""

from time import time
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Connection


revision: str = "c2ee8ad05a34"
down_revision: Union[str, Sequence[str], None] = "a4c8e2f6b1d9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The live tables made these types. They are created here only when missing,
# and never dropped: the live tables use them too.
EXCHANGE_ID_ENUM = postgresql.ENUM(
    "KUCOIN",
    "BINANCE",
    "OKX",
    "HYPERLIQUID",
    name="exchange_id_enum",
    create_type=False,
)
SETTINGS_EXCHANGE_ENUM = postgresql.ENUM(
    "KUCOIN", "BINANCE", "OKX", "HYPERLIQUID", name="exchangeid", create_type=False
)
QUOTE_ASSETS_ENUM = postgresql.ENUM(
    "USDT", "USDC", "BTC", "ETH", "TRY", name="quoteassets", create_type=False
)
KLINE_INTERVALS_ENUM = postgresql.ENUM(
    "one_minute",
    "three_minutes",
    "five_minutes",
    "fifteen_minutes",
    "thirty_minutes",
    "one_hour",
    "two_hours",
    "four_hours",
    "six_hours",
    "eight_hours",
    "twelve_hours",
    "one_day",
    "three_days",
    "one_week",
    "one_month",
    name="binanceklineintervals",
    create_type=False,
)
CLOSE_CONDITIONS_ENUM = postgresql.ENUM(
    "timestamp", "market_reversal", name="closeconditions", create_type=False
)
MARKET_TYPE_ENUM = postgresql.ENUM(
    "SPOT", "MARGIN", "FUTURES", name="markettype", create_type=False
)
STATUS_ENUM = postgresql.ENUM(
    "all",
    "inactive",
    "pending",
    "active",
    "completed",
    "error",
    "closed",
    name="status",
    create_type=False,
)
# POSITION is a Postgres keyword that cannot name a type unquoted.
POSITION_ENUM = postgresql.ENUM(
    "long", "short", name="position", quote=True, create_type=False
)
ORDER_STATUS_ENUM = postgresql.ENUM(
    "NEW",
    "PARTIALLY_FILLED",
    "FILLED",
    "CANCELED",
    "REJECTED",
    "EXPIRED",
    name="orderstatus",
    create_type=False,
)
DEAL_TYPE_ENUM = postgresql.ENUM(
    "base_order",
    "take_profit",
    "stop_loss",
    "trailing_profit",
    "panic_close",
    "algorithmic_close",
    "conversion",
    "margin_short",
    name="dealtype",
    create_type=False,
)
ENUM_TYPES = (
    EXCHANGE_ID_ENUM,
    SETTINGS_EXCHANGE_ENUM,
    QUOTE_ASSETS_ENUM,
    KLINE_INTERVALS_ENUM,
    CLOSE_CONDITIONS_ENUM,
    MARKET_TYPE_ENUM,
    STATUS_ENUM,
    POSITION_ENUM,
    ORDER_STATUS_ENUM,
    DEAL_TYPE_ENUM,
)

LEVERAGE_CONSTRAINT = "ck_paper_bot_futures_leverage_range"
LEVERAGE_RANGE = "futures_leverage >= 1 AND futures_leverage <= 5"
SETTINGS_ID = "autotrade_settings"

# (name, table, columns, unique)
INDEXES = (
    ("ix_paper_deal_id", "paper_deal", ["id"], True),
    ("ix_paper_bot_id", "paper_bot", ["id"], True),
    ("ix_paper_bot_pair", "paper_bot", ["pair"], False),
    ("ix_paper_bot_fiat", "paper_bot", ["fiat"], False),
    ("ix_paper_bot_deal_id", "paper_bot", ["deal_id"], False),
    ("ix_paper_order_id", "paper_order", ["id"], True),
    ("ix_paper_order_bot_id", "paper_order", ["bot_id"], False),
    ("ix_paper_order_client_oid", "paper_order", ["client_oid"], False),
)

# The settings a fresh database gets (SettingsDocument's defaults), for
# columns the live settings row does not give.
DEFAULT_SETTINGS = {
    "autotrade": False,
    "base_order_size": 15.0,
    "trailing": False,
    "trailing_deviation": 3.0,
    "trailing_profit": 2.4,
    "stop_loss": 0.0,
    "take_profit": 2.3,
    "max_request": 950,
    "telegram_signals": True,
    "max_active_autotrade_bots": 1,
    "grid_allocation_pct": 1.0,
    "grid_cash_reserve_pct": 0.0,
    "grid_total_margin": 1.0,
    "grid_level_count": 3,
    "grid_max_active_ladders": 3,
    "max_margin_per_ladder_pct": 0.25,
    "enable_grid_ladders": False,
    "autoswitch": True,
    "close_condition": "timestamp",
}
# Always set on the paper row: paper bots trade Hyperliquid futures, which
# settle in USDC. Autotrade starts off, so paper bots open only once it is
# switched on. Paper trading has no grid ladders.
PAPER_SETTINGS = {
    "id": SETTINGS_ID,
    "exchange_id": "HYPERLIQUID",
    "fiat": "USDC",
    "autotrade": False,
    "enable_grid_ladders": False,
}
# (table, column, parent table). The names are PostgreSQL's default names.
FOREIGN_KEYS = (
    ("paper_bot", "deal_id", "paper_deal"),
    ("paper_order", "bot_id", "paper_bot"),
)
# Values for rows that lack a required column. A column that is not here has no
# neutral value: it can only be added to a table without rows.
BACKFILL: dict[str, dict] = {
    "paper_deal": {
        "recovery_cancelled": False,
        "current_price": 0.0,
        "take_profit_price": 0.0,
        "trailing_profit_price": 0.0,
        "stop_loss_price": 0.0,
        "opening_price": 0.0,
        "opening_qty": 0.0,
        "closing_price": 0.0,
        "closing_qty": 0.0,
        "total_funding": 0.0,
    },
    "paper_autotrade": {**DEFAULT_SETTINGS, **PAPER_SETTINGS, "updated_at": 0.0},
}


def paper_deal_table() -> list[sa.Column | sa.Constraint]:
    return [
        sa.Column("conditional_close_order", sa.JSON(), nullable=True),
        sa.Column("entry_client_oid", sa.String(), nullable=True),
        sa.Column("recovery_cancelled", sa.Boolean(), nullable=False),
        sa.Column("base_order_size", sa.Float(), nullable=True),
        sa.Column("current_price", sa.Float(), nullable=False),
        sa.Column("take_profit_price", sa.Float(), nullable=False),
        sa.Column("trailing_profit_price", sa.Float(), nullable=False),
        sa.Column("stop_loss_price", sa.Float(), nullable=False),
        sa.Column("total_interests", sa.Float(), nullable=True),
        sa.Column("total_commissions", sa.Float(), nullable=True),
        sa.Column("margin_loan_id", sa.BigInteger(), nullable=True),
        sa.Column("margin_repay_id", sa.BigInteger(), nullable=True),
        sa.Column("opening_price", sa.Float(), nullable=False),
        sa.Column("opening_qty", sa.Float(), nullable=False),
        sa.Column("current_position_qty", sa.Float(), nullable=True),
        sa.Column("opening_timestamp", sa.BigInteger(), nullable=True),
        sa.Column("closing_price", sa.Float(), nullable=False),
        sa.Column("closing_qty", sa.Float(), nullable=False),
        sa.Column("closing_timestamp", sa.BigInteger(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("total_funding", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    ]


def paper_bot_table() -> list[sa.Column | sa.Constraint]:
    return [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("pair", sa.String(), nullable=False),
        sa.Column(
            "exchange_id", EXCHANGE_ID_ENUM, nullable=False, server_default="KUCOIN"
        ),
        sa.Column("fiat", sa.String(), nullable=False),
        sa.Column("quote_asset", QUOTE_ASSETS_ENUM, nullable=False),
        sa.Column("fiat_order_size", sa.Float(), nullable=False),
        sa.Column("futures_leverage", sa.Integer(), nullable=False),
        sa.Column("candlestick_interval", KLINE_INTERVALS_ENUM, nullable=True),
        sa.Column("close_condition", CLOSE_CONDITIONS_ENUM, nullable=True),
        sa.Column("cooldown", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("updated_at", sa.Float(), nullable=False),
        sa.Column("entry_mode", sa.String(), nullable=False),
        sa.Column("entry_price", sa.Float(), nullable=True),
        sa.Column("entry_expires_at", sa.Float(), nullable=False),
        sa.Column("logs", sa.JSON(), nullable=True),
        sa.Column("mode", sa.String(), nullable=False),
        sa.Column("market_type", MARKET_TYPE_ENUM, nullable=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("status", STATUS_ENUM, nullable=True),
        sa.Column("stop_loss", sa.Float(), nullable=False),
        sa.Column("take_profit", sa.Float(), nullable=False),
        sa.Column("trailing", sa.Boolean(), nullable=False),
        sa.Column("trailing_deviation", sa.Float(), nullable=False),
        sa.Column("trailing_profit", sa.Float(), nullable=False),
        sa.Column("position", POSITION_ENUM, nullable=True),
        sa.Column("deal_id", sa.Uuid(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["deal_id"], ["paper_deal.id"], ondelete="CASCADE"),
        sa.CheckConstraint(LEVERAGE_RANGE, name=LEVERAGE_CONSTRAINT),
    ]


def paper_order_table() -> list[sa.Column | sa.Constraint]:
    return [
        sa.Column("order_type", sa.String(), nullable=False),
        sa.Column("time_in_force", sa.String(), nullable=False),
        sa.Column("order_id", sa.String(), nullable=False),
        sa.Column("client_oid", sa.String(), nullable=True),
        sa.Column("requested_qty", sa.Float(), nullable=False),
        sa.Column("stop_price", sa.Float(), nullable=False),
        sa.Column("order_side", sa.String(), nullable=False),
        sa.Column("pair", sa.String(), nullable=False),
        sa.Column("qty", sa.Float(), nullable=False),
        sa.Column("status", ORDER_STATUS_ENUM, nullable=False),
        sa.Column("price", sa.Float(), nullable=False),
        sa.Column("deal_type", DEAL_TYPE_ENUM, nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("timestamp", sa.BigInteger(), nullable=True),
        sa.Column("bot_id", sa.Uuid(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["bot_id"], ["paper_bot.id"], ondelete="CASCADE"),
    ]


def paper_autotrade_table() -> list[sa.Column | sa.Constraint]:
    return [
        sa.Column("autotrade", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.Float(), nullable=False),
        sa.Column("base_order_size", sa.Float(), nullable=False),
        sa.Column("trailing", sa.Boolean(), nullable=False),
        sa.Column("trailing_deviation", sa.Float(), nullable=False),
        sa.Column("trailing_profit", sa.Float(), nullable=False),
        sa.Column("stop_loss", sa.Float(), nullable=False),
        sa.Column("take_profit", sa.Float(), nullable=False),
        sa.Column("fiat", sa.String(), nullable=False),
        sa.Column("max_request", sa.Integer(), nullable=False),
        sa.Column("telegram_signals", sa.Boolean(), nullable=False),
        sa.Column("max_active_autotrade_bots", sa.Integer(), nullable=False),
        sa.Column("grid_allocation_pct", sa.Float(), nullable=False),
        sa.Column("grid_cash_reserve_pct", sa.Float(), nullable=False),
        sa.Column("grid_total_margin", sa.Float(), nullable=False),
        sa.Column("grid_level_count", sa.Integer(), nullable=False),
        sa.Column("grid_max_active_ladders", sa.Integer(), nullable=False),
        sa.Column("max_margin_per_ladder_pct", sa.Float(), nullable=False),
        sa.Column("enable_grid_ladders", sa.Boolean(), nullable=False),
        sa.Column("autoswitch", sa.Boolean(), nullable=False),
        sa.Column("exchange_id", SETTINGS_EXCHANGE_ENUM, nullable=False),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("close_condition", CLOSE_CONDITIONS_ENUM, nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id"),
    ]


# Parents before children: the foreign keys need their targets.
TABLES = (
    ("paper_deal", paper_deal_table),
    ("paper_bot", paper_bot_table),
    ("paper_order", paper_order_table),
    ("paper_autotrade", paper_autotrade_table),
)


def repair_columns(
    bind: Connection, table: str, declared: list[sa.Column | sa.Constraint]
) -> None:
    """Add the missing columns of an existing table and make the required ones
    NOT NULL, after filling their empty values."""
    existing = {
        column["name"]: column["nullable"]
        for column in sa.inspect(bind).get_columns(table)
    }
    for column in (item for item in declared if isinstance(item, sa.Column)):
        name = column.name
        required = not column.nullable
        if name not in existing:
            # Nullable until the rows are filled below.
            column.nullable = True
            op.add_column(table, column)
        if not required or not existing.get(name, True):
            continue
        if name in BACKFILL.get(table, {}):
            rows = sa.table(table, sa.column(name, column.type))
            bind.execute(
                rows.update()
                .where(rows.c[name].is_(None))
                .values({name: BACKFILL[table][name]})
            )
        with op.batch_alter_table(table) as batch:
            batch.alter_column(name, existing_type=column.type, nullable=False)


def seed_paper_settings(bind: Connection) -> None:
    """Add the paper settings row when it is missing, copied from the live
    settings row where both tables have the column."""
    inspector = sa.inspect(bind)
    paper_columns = {
        column["name"] for column in inspector.get_columns("paper_autotrade")
    }
    # Typed enum columns, so Postgres receives enum values.
    enum_columns = {
        "exchange_id": SETTINGS_EXCHANGE_ENUM,
        "close_condition": CLOSE_CONDITIONS_ENUM,
    }
    paper = sa.table(
        "paper_autotrade",
        *(sa.column(name, enum_columns.get(name)) for name in paper_columns),
    )
    if bind.execute(sa.select(paper.c.id).where(paper.c.id == SETTINGS_ID)).first():
        return

    live_row: dict = {}
    if inspector.has_table("autotrade"):
        live_columns = {
            column["name"] for column in inspector.get_columns("autotrade")
        } & paper_columns
        live = sa.table("autotrade", *(sa.column(name) for name in live_columns))
        row = bind.execute(sa.select(*live.c).where(live.c.id == SETTINGS_ID)).first()
        if row is not None:
            live_row = {
                key: value for key, value in row._mapping.items() if value is not None
            }

    values = {
        **DEFAULT_SETTINGS,
        **live_row,
        **PAPER_SETTINGS,
        "updated_at": time() * 1000,
    }
    bind.execute(
        paper.insert().values(
            {key: value for key, value in values.items() if key in paper_columns}
        )
    )


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for enum_type in ENUM_TYPES:
            enum_type.create(bind, checkfirst=True)

    for table, columns in TABLES:
        if sa.inspect(bind).has_table(table):
            repair_columns(bind, table, columns())
        else:
            op.create_table(table, *columns())

    # Before the foreign keys: PostgreSQL needs a unique key on each parent id,
    # and the unique id index gives one to a table that lost its primary key.
    inspector = sa.inspect(bind)
    for name, table, columns, unique in INDEXES:
        existing = {index["name"] for index in inspector.get_indexes(table)}
        if name not in existing:
            op.create_index(name, table, columns, unique=unique)

    for table, column, parent in FOREIGN_KEYS:
        keys = sa.inspect(bind).get_foreign_keys(table)
        if not any(key["constrained_columns"] == [column] for key in keys):
            with op.batch_alter_table(table) as batch:
                batch.create_foreign_key(
                    f"{table}_{column}_fkey",
                    parent,
                    [column],
                    ["id"],
                    ondelete="CASCADE",
                )

    checks = {check["name"] for check in inspector.get_check_constraints("paper_bot")}
    if LEVERAGE_CONSTRAINT not in checks:
        with op.batch_alter_table("paper_bot") as batch:
            batch.create_check_constraint(LEVERAGE_CONSTRAINT, LEVERAGE_RANGE)

    seed_paper_settings(bind)


def downgrade() -> None:
    """Drop the paper tables and their paper history. The enum types stay:
    the live tables use them."""
    bind = op.get_bind()
    for table, _ in reversed(TABLES):
        if sa.inspect(bind).has_table(table):
            op.drop_table(table)
