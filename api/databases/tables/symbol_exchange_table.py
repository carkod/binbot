from pybinbot import ExchangeId
from sqlalchemy import Column, Enum, Float, ForeignKey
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
        default=None,
        description="The symbol as this exchange names it, for example "
        "BTC-USDT-SWAP on OKX or xyz:TSLA on Hyperliquid. Use it in every "
        "request to the exchange; it cannot be built from symbol_id.",
    )
    min_size: float | None = Field(
        default=None,
        description="Minimum size in base units for spot or contracts for futures",
    )
    price_significant_figures: int | None = Field(
        default=None,
        description="Most significant figures a price may have (Hyperliquid: "
        "5), on top of the price_precision decimal limit. None where the "
        "exchange uses a fixed tick_size.",
    )
    taker_fee_rate: float | None = Field(
        default=None,
        description="Taker fee as a ratio of notional (0.0006 is 0.06%). "
        "KuCoin's is the contract's standard rate; Hyperliquid's is the rate "
        "of binbot's account. None until ingested.",
    )
    max_leverage: int | None = Field(
        default=None,
        description="Highest leverage this exchange allows for the symbol. "
        "None when the exchange catalog does not report it.",
    )
    symbol: "SymbolTable" = Relationship(back_populates="exchange_values")
