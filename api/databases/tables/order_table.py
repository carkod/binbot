from typing import TYPE_CHECKING, Optional
from pydantic import ValidationInfo, field_validator
from pybinbot import DealType, OrderStatus
from sqlmodel import Field, Relationship, SQLModel
from uuid import UUID, uuid4
from sqlalchemy import BigInteger

if TYPE_CHECKING:
    from api.databases.tables.bot_table import BotTable, PaperBotTable


class OrderTableBase(SQLModel):
    """
    Order columns shared by ExchangeOrderTable and PaperOrderTable.

    Columns use sa_type, never sa_column: a Column object can belong to one
    table only. Each table adds its own bot_id foreign key.

    id: our row id. order_id is the exchange's identifier.
    """

    order_type: str = Field(
        description="Because every exchange has different naming, we should keep it as a str rather than OrderType enum"
    )
    time_in_force: str
    order_id: str = Field(nullable=False, description="Exchange order identifier")
    client_oid: str | None = Field(default=None, index=True)
    requested_qty: float = Field(default=0)
    stop_price: float = Field(default=0)
    order_side: str = Field(
        description="Because every exchange has different naming, we should keep it as a str rather than OrderType enum"
    )
    pair: str
    qty: float
    status: OrderStatus
    price: float
    deal_type: DealType
    id: UUID = Field(
        primary_key=True, default_factory=uuid4, nullable=False, unique=True, index=True
    )
    timestamp: int = Field(sa_type=BigInteger, nullable=True)

    if TYPE_CHECKING:
        # Every order table links its own bot table.
        bot_id: UUID | None

    model_config = {
        "from_attributes": True,
        "use_enum_values": True,
        "json_schema_extra": {
            "description": "Most fields are optional. Deal field is generated internally, orders are filled up by Exchange",
            "examples": [
                {
                    "order_type": "LIMIT",
                    "time_in_force": "GTC",
                    "timestamp": 0,
                    "order_id": 0,
                    "order_side": "BUY",
                    "pair": "",
                    "qty": 0,
                    "status": "",
                    "price": 0,
                }
            ],
        },
    }

    @field_validator("price", "qty")
    @classmethod
    def validate_str_numbers(cls, v, info: ValidationInfo):
        if isinstance(v, str):
            return float(v)
        elif isinstance(v, int):
            return float(v)
        elif isinstance(v, float):
            return v
        else:
            raise ValueError(f"{info.field_name} must be float")

    @field_validator("order_id")
    @classmethod
    def validate_order_id(cls, v, info: ValidationInfo):
        if isinstance(v, str):
            return v
        elif isinstance(v, int):
            return str(v)
        else:
            raise ValueError(f"{info.field_name} must be str or int")


class ExchangeOrderTable(OrderTableBase, table=True):
    """
    Data provided by Crypto Exchange,
    therefore they should be all be strings

    This should be an immutable source of truth
    whatever shape comes from third party provider,
    should be stored the same way
    """

    __tablename__ = "exchange_order"

    # Relationships
    bot_id: Optional[UUID] = Field(
        default=None, foreign_key="bot.id", ondelete="CASCADE", index=True
    )
    bot: Optional["BotTable"] = Relationship(back_populates="orders")


class PaperOrderTable(OrderTableBase, table=True):
    """
    Order of a paper trading bot, filled by the simulated exchange.
    """

    __tablename__ = "paper_order"

    bot_id: Optional[UUID] = Field(
        default=None, foreign_key="paper_bot.id", ondelete="CASCADE", index=True
    )
    bot: Optional["PaperBotTable"] = Relationship(back_populates="orders")
