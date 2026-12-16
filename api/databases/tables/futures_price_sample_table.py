from datetime import datetime

from sqlalchemy import Column, DateTime, Index, UniqueConstraint
from sqlmodel import Field, SQLModel


class FuturesPriceSampleTable(SQLModel, table=True):
    """Short rolling history from existing KuCoin futures market requests."""

    __tablename__ = "futures_price_sample"
    __table_args__ = (
        UniqueConstraint(
            "source", "recorded_at", "symbol", name="uq_futures_price_sample_snapshot"
        ),
        Index("ix_futures_price_sample_source_recorded_at", "source", "recorded_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    source: str = Field(nullable=False, max_length=32)
    recorded_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    symbol: str = Field(nullable=False, max_length=64)
    last_price: float = Field(nullable=False)
    price_change_percent: float = Field(nullable=False)
    turnover_24h: float = Field(nullable=False)
    # The market breadth cron runs just after each 15m boundary. These columns
    # describe the candle that closed at that boundary (recorded_at floored to
    # 15 minutes); the other writers leave them empty.
    turnover_15m: float | None = Field(
        default=None,
        description="USDT turnover of the 15m candle that closed at the boundary",
    )
    candle_price_change: float | None = Field(
        default=None,
        description="Close versus open of that candle, in percent",
    )
    open_interest: float | None = Field(
        default=None,
        description="Open interest in contracts at the boundary",
    )
