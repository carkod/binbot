from typing import TYPE_CHECKING, Optional
from uuid import UUID, uuid4

from pybinbot import (
    BinanceKlineIntervals,
    CloseConditions,
    ExchangeId,
    MarketType,
    Position,
    QuoteAssets,
    Status,
    timestamp,
)
from pydantic import field_validator
from sqlalchemy import JSON, CheckConstraint, Column, Enum
from sqlmodel import Field, Relationship, SQLModel

from api.databases.tables.deal_table import DealTable
from api.databases.tables.order_table import ExchangeOrderTable
from api.databases.tables.recovery_bot_table import RecoveryBotTable

# avoids circular imports
# https://sqlmodel.tiangolo.com/tutorial/code-structure/#hero-model-file
if TYPE_CHECKING:
    from pybinbot import BotModel


class BotTable(SQLModel, table=True):
    __tablename__ = "bot"
    __table_args__ = (
        CheckConstraint(
            "futures_leverage >= 1 AND futures_leverage <= 5",
            name="ck_bot_futures_leverage_range",
        ),
    )

    id: Optional[UUID] = Field(
        default_factory=uuid4, primary_key=True, index=True, nullable=False, unique=True
    )
    signal_id: int | None = Field(
        default=None, foreign_key="signals.id", ondelete="SET NULL", index=True
    )
    pair: str = Field(index=True)
    exchange_id: ExchangeId = Field(
        default=ExchangeId.KUCOIN,
        sa_column=Column(
            Enum(ExchangeId, name="exchange_id_enum"),
            nullable=False,
            server_default=ExchangeId.KUCOIN.name,
        ),
        description=(
            "Exchange the bot trades on, taken from the autotrade settings when "
            "the bot is created. Those settings cannot change while a bot is open."
        ),
    )
    fiat: str = Field(default="USDC", index=True)
    quote_asset: QuoteAssets = Field(default=QuoteAssets.USDC)
    fiat_order_size: float = Field(
        default=15, ge=0, description="Min Binance 0.0001 BNB approx 15USD"
    )
    futures_leverage: int = Field(
        default=1,
        ge=1,
        le=5,
        nullable=False,
        description="Leverage for this futures bot (1x–5x)",
    )
    candlestick_interval: BinanceKlineIntervals = Field(
        default=BinanceKlineIntervals.fifteen_minutes,
        sa_column=Column(Enum(BinanceKlineIntervals)),
    )
    close_condition: CloseConditions = Field(
        default=CloseConditions.timestamp,
        sa_column=Column(Enum(CloseConditions)),
    )
    cooldown: int = Field(
        default=0,
        description="cooldown period in minutes before opening next bot with same pair",
    )
    created_at: float = Field(default_factory=timestamp)
    updated_at: float = Field(default_factory=timestamp)
    entry_mode: str = Field(default="immediate", nullable=False)
    entry_price: float | None = Field(default=None, nullable=True)
    entry_expires_at: float = Field(
        default_factory=lambda: timestamp() + 15 * 60 * 1000, nullable=False
    )
    logs: list = Field(default_factory=list, sa_column=Column(JSON))
    mode: str = Field(default="manual")
    market_type: MarketType = Field(
        default=MarketType.SPOT, sa_column=Column(Enum(MarketType))
    )
    name: str = Field(default="Default bot")
    status: Status = Field(default=Status.inactive, sa_column=Column(Enum(Status)))
    stop_loss: float = Field(
        default=0,
        description=(
            "Budgeted stop loss percent, measured from entry_price for planned "
            "immediate entries and from the fill otherwise. Its risk budget is "
            "fiat_order_size * futures_leverage * stop_loss / 100; planned futures "
            "entries cap contracts so the loss at the stop stays within it. The "
            "actual stop is deal.stop_loss_price."
        ),
    )
    take_profit: float = Field(default=0)
    trailing: bool = Field(default=False)
    trailing_deviation: float = Field(
        default=0,
        ge=-1,
        le=101,
        description="Set trailing_deviation once trailing_profit is broken first time",
    )
    trailing_profit: float = Field(
        default=0,
        ge=-1,
        le=101,
        description="Equivalent to take_profit but it moves dynamically based on current price",
    )
    position: Position = Field(default=Position.long, sa_column=Column(Enum(Position)))

    # Table relationships filled up internally
    orders: list[ExchangeOrderTable] = Relationship(
        back_populates="bot",
        sa_relationship_kwargs={
            "lazy": "joined",
            "single_parent": True,
            "order_by": "ExchangeOrderTable.timestamp",
        },
    )
    deal_id: Optional[UUID] = Field(
        default=None, foreign_key="deal.id", ondelete="CASCADE", index=True
    )
    # lazy option will allow objects to be nested when transformed for json return
    deal: DealTable = Relationship(
        sa_relationship_kwargs={"lazy": "joined", "single_parent": True}
    )
    recovery_mode_id: Optional[UUID] = Field(
        default=None,
        foreign_key="recovery_bot_table.id",
        index=True,
        unique=True,
    )
    recovery_params: Optional[RecoveryBotTable] = Relationship(
        sa_relationship_kwargs={
            "foreign_keys": "[BotTable.recovery_mode_id]",
            "lazy": "joined",
            "single_parent": True,
            "cascade": "all, delete-orphan",
            "uselist": False,
        }
    )

    model_config = {
        "from_attributes": True,
        "use_enum_values": True,
    }

    @classmethod
    def from_model(cls, model: "BotModel") -> "BotTable":
        """
        Converts a BotModel instance into a BotTable instance for CRUD operations.
        """
        # Use only the fields defined on BotTable
        data = {
            field: getattr(model, field)
            for field in cls.model_fields.keys()
            if hasattr(model, field)
        }
        return cls(**data)

    @field_validator("logs", mode="before")
    def validate_logs(cls, v, info):
        return v

    @field_validator("trailing")
    @classmethod
    def validate_trailing(cls, v, values):
        if v and values.get("trailing_deviation") == 0:
            raise ValueError("Trailing deviation must be set if trailing is enabled")

        if v and values.get("trailing_profit") == 0:
            raise ValueError("Trailing profit must be set if trailing is enabled")

        return v
