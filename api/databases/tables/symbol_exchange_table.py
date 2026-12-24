from pybinbot import ExchangeId
from sqlalchemy import Column, Enum, Float, ForeignKey, String
from sqlmodel import Field, Relationship, SQLModel

from api.databases.tables.symbol_table import SymbolTable


class SymbolExchangeTable(SQLModel, table=True):
    __tablename__ = "symbol_exchange"

    id: int | None = Field(
        default=None, primary_key=True, sa_column_kwargs={"autoincrement": True}
    )
    exchange_id: ExchangeId = Field(
        sa_column=Column(Enum(ExchangeId, name="exchange_id_enum"))
    )
    symbol_id: str = Field(
        sa_column=Column(ForeignKey("symbol.id", ondelete="CASCADE"))
    )
    min_notional: float = Field(
        default=0,
        sa_column=Column(Float),
        description="Minimum price x qty value for this exchange",
    )
    is_margin_trading_allowed: bool = Field(default=False)
    price_precision: int = Field(
        default=0,
        description="Usually there are 2 price precisions, one for base and another for quote, here we usually indicate quote, since we always use the same base: USDC",
    )
    qty_precision: int = Field(default=0)
    multiplier: float = Field(
        default=1.0,
        sa_column=Column(Float, nullable=False, server_default="1.0"),
        description="Futures contract multiplier: quantity of the underlying "
        "asset represented by one contract (e.g. KuCoin XBTUSDTM=0.001). "
        "Not meaningful for spot/margin, where it stays 1.0.",
    )
    tick_size: float | None = Field(
        default=None,
        sa_column=Column(Float, nullable=True),
        description="Exchange price increment (KuCoin futures tickSize, spot "
        "priceIncrement). Exact even when it is not a power of ten.",
    )
    lot_size: float | None = Field(
        default=None,
        sa_column=Column(Float, nullable=True),
        description="Exchange quantity increment (KuCoin futures lotSize in "
        "contracts, spot baseIncrement).",
    )
    instrument_id: str | None = Field(
        default=None, description="Native instrument identifier on the exchange"
    )
    min_size: float | None = Field(
        default=None,
        description="Minimum size in base units for spot or contracts for futures",
    )
    listing_reason: str = Field(
        default="",
        sa_column=Column(String, nullable=False, server_default=""),
        description="Why this exchange does not accept new trades for the pair "
        "(delisted, suspended, at risk). Empty when it does. Re-ingestion owns "
        "this value; operator blacklists stay on SymbolTable.",
    )
    symbol: "SymbolTable" = Relationship(back_populates="exchange_values")
