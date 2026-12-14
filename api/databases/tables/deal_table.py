from uuid import uuid4, UUID
from sqlmodel import SQLModel, Field, Relationship
from typing import Optional, TYPE_CHECKING
from sqlalchemy import Column, BigInteger, Float, JSON
from pydantic import field_validator

# avoids circular imports
if TYPE_CHECKING:
    from api.databases.tables.bot_table import BotTable


class DealBase(SQLModel):
    """
    Database schema for deals

    It should match DealModel
    """

    position_size_pct: float = Field(default=25, gt=0, le=100)
    position_size_reference_price: float = Field(default=0, ge=0)
    position_size_order: dict | None = Field(default=None, sa_column=Column(JSON))
    conditional_close_order: dict | None = Field(default=None, sa_column=Column(JSON))
    entry_client_oid: str | None = Field(default=None)
    recovery_cancelled: bool = Field(default=False)

    base_order_size: float = Field(default=0, gt=-1, sa_column=Column(Float()))
    current_price: float = Field(default=0)
    take_profit_price: float = Field(
        default=0,
        description="derived from take_profit, while this price gets updated according to market, take_profit percentage doesn't",
    )
    trailing_stop_loss_price: float = Field(
        default=0,
        description="take_profit but for trailing, to avoid confusion, trailing_profit_price always be > trailing_stop_loss_price, and it cannot be triggered unless it's above opening_price",
    )
    trailing_profit_price: float = Field(default=0)
    stop_loss_price: float = Field(
        default=0,
        description=(
            "Actual stop loss trigger price protecting the position, derived from "
            "the budgeted bot.stop_loss: from entry_price for planned immediate "
            "entries, otherwise from the fill (opening_price)."
        ),
    )

    # fields for margin trading
    total_interests: float = Field(default=0, gt=-1, sa_column=Column(Float()))
    total_commissions: float = Field(default=0, gt=-1, sa_column=Column(Float()))
    margin_loan_id: int = Field(
        default=0,
        description="Txid from Binance. This is used to check if there is a loan, 0 means no loan",
        sa_column=Column(BigInteger()),
    )
    margin_repay_id: int = Field(
        default=0,
        gt=-1,
        description="= 0, it has not been repaid",
        sa_column=Column(BigInteger()),
    )

    # Refactored deal prices that combine both margin and spot
    opening_price: float = Field(
        default=0,
        description="buy price (long spot) or short sell price (short margin trading)",
    )
    opening_qty: float = Field(
        default=0,
        description=(
            "Historical quantity filled by the opening order. Unlike "
            "current_position_qty, this does not shrink after partial exits or ADL."
        ),
    )
    current_position_qty: float = Field(
        default=0,
        ge=0,
        sa_column=Column(Float()),
        description=(
            "Remaining open position quantity reported by the exchange. Unlike "
            "opening_qty, this can shrink after partial exits or ADL and becomes "
            "zero when the position is flat."
        ),
    )
    opening_timestamp: int = Field(default=0, sa_column=Column(BigInteger()))
    closing_price: float = Field(
        default=0,
        description="sell price (long spot) or buy back price (short margin trading)",
    )
    closing_qty: float = Field(
        default=0,
        description="sell quantity (long spot) or buy back quantity (short margin trading)",
    )
    closing_timestamp: int = Field(
        default=0,
        sa_column=Column(BigInteger()),
    )


class DealTable(DealBase, table=True):
    """
    Data model that is used for operations,
    so it should all be numbers (int or float)
    """

    __tablename__ = "deal"

    id: UUID = Field(default_factory=uuid4, primary_key=True, index=True, unique=True)

    # Relationships
    bot: Optional["BotTable"] = Relationship(back_populates="deal", cascade_delete=True)

    @field_validator("margin_loan_id", mode="before")
    @classmethod
    def validate_margin_loan_id(cls, value):
        if isinstance(value, float):
            return int(value)

    @field_validator("margin_loan_id", mode="after")
    @classmethod
    def cast_float(cls, value):
        if isinstance(value, float):
            return int(value)
