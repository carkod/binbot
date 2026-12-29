from uuid import UUID, uuid4

from pybinbot import OrderStatus
from sqlalchemy import BigInteger, Column
from sqlmodel import Field, SQLModel


class PaperExchangeOrderTable(SQLModel, table=True):
    """
    The simulated exchange's own order book: what a real exchange would know
    about each paper order. paper_order holds the bot's record of the same
    order and is written by the deal code, never by the simulator.

    An order fills at most once, so its fill is stored on the order.
    """

    __tablename__ = "paper_exchange_order"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    order_id: str = Field(unique=True, index=True)
    client_oid: str | None = Field(default=None, index=True)
    symbol: str = Field(index=True)
    side: str = Field(description="OrderSide value")
    order_type: str = Field(description="limit or market")
    time_in_force: str = Field(default="GTC")
    size: float
    price: float = Field(default=0, description="Limit price; 0 at market")
    trigger_price: float = Field(default=0, description="0 for a normal order")
    trigger_direction: str | None = Field(
        default=None, description="StopDirection value"
    )
    triggered: bool = Field(default=False)
    reduce_only: bool = Field(default=False)
    status: str = Field(default=OrderStatus.NEW.value, index=True)
    filled_size: float = Field(default=0)
    avg_price: float = Field(default=0)
    fee: float = Field(default=0)
    created_at: int = Field(sa_column=Column(BigInteger, nullable=False))
    updated_at: int = Field(sa_column=Column(BigInteger, nullable=False))
    checked_at: int = Field(
        sa_column=Column(BigInteger, nullable=False),
        description="Candles before this time have been matched against the order",
    )
