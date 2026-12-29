from uuid import uuid4, UUID
from sqlmodel import SQLModel, Field, Relationship
from typing import Optional, TYPE_CHECKING
from sqlalchemy import BigInteger, Float, JSON
from pydantic import field_validator

# avoids circular imports
if TYPE_CHECKING:
    from api.databases.tables.bot_table import BotTable, PaperBotTable


class DealBase(SQLModel):
    """
    Database schema for deals, shared by DealTable and PaperDealTable

    It should match DealModel. Columns use sa_type, never sa_column: a
    Column object can belong to one table only.
    """

    conditional_close_order: dict | None = Field(default=None, sa_type=JSON)
    entry_client_oid: str | None = Field(default=None)
    recovery_cancelled: bool = Field(default=False)

    base_order_size: float = Field(default=0, gt=-1, sa_type=Float, nullable=True)
    current_price: float = Field(default=0)
    take_profit_price: float = Field(
        default=0,
        description="derived from take_profit, while this price gets updated according to market, take_profit percentage doesn't",
    )
    trailing_profit_price: float = Field(default=0)
    stop_loss_price: float = Field(
        default=0,
        description=(
            "The only stop price protecting the position. It starts from the "
            "budgeted bot.stop_loss (from entry_price for planned immediate "
            "entries, otherwise from the fill) and becomes the trailing stop "
            "once it moves past the fill into profit."
        ),
    )

    # fields for margin trading
    total_interests: float = Field(default=0, gt=-1, sa_type=Float, nullable=True)
    total_commissions: float = Field(default=0, gt=-1, sa_type=Float, nullable=True)
    margin_loan_id: int = Field(
        default=0,
        description="Txid from Binance. This is used to check if there is a loan, 0 means no loan",
        sa_type=BigInteger,
        nullable=True,
    )
    margin_repay_id: int = Field(
        default=0,
        gt=-1,
        description="= 0, it has not been repaid",
        sa_type=BigInteger,
        nullable=True,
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
        sa_type=Float,
        nullable=True,
        description=(
            "Remaining open position quantity reported by the exchange. Unlike "
            "opening_qty, this can shrink after partial exits or ADL and becomes "
            "zero when the position is flat."
        ),
    )
    opening_timestamp: int = Field(default=0, sa_type=BigInteger, nullable=True)
    closing_price: float = Field(
        default=0,
        description="sell price (long spot) or buy back price (short margin trading)",
    )
    closing_qty: float = Field(
        default=0,
        description="sell quantity (long spot) or buy back quantity (short margin trading)",
    )
    closing_timestamp: int = Field(default=0, sa_type=BigInteger, nullable=True)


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


class PaperDealTable(DealBase, table=True):
    """
    Deal of a paper trading bot. Same columns as DealTable, plus the funding
    the simulated exchange books over the life of the position.
    """

    __tablename__ = "paper_deal"

    id: UUID = Field(default_factory=uuid4, primary_key=True, index=True, unique=True)
    total_funding: float = Field(
        default=0,
        description=(
            "Funding paid (negative) or received (positive) over the life of "
            "the position, in fiat"
        ),
    )

    # Relationships
    bot: Optional["PaperBotTable"] = Relationship(
        back_populates="deal", cascade_delete=True
    )
