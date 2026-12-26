"""Seven-day per-contract execution notional history."""

from datetime import datetime

from sqlalchemy import BigInteger, Column, DateTime, Float, Index
from sqlmodel import Field, SQLModel

KUCOIN_SOURCE = "kucoin_futures"
HYPERLIQUID_SOURCE = "hyperliquid_futures"


def cvd_source(symbol: str) -> str:
    """The feed that collects a contract: KuCoin USDT futures end in USDTM,
    Hyperliquid perps in USDCM."""
    return HYPERLIQUID_SOURCE if symbol.endswith("USDCM") else KUCOIN_SOURCE


class CvdBucketTable(SQLModel, table=True):
    __tablename__ = "cvd_bucket"
    __table_args__ = (Index("ix_cvd_bucket_minute", "minute"),)

    source: str = Field(primary_key=True, max_length=32)
    symbol: str = Field(primary_key=True, max_length=64)
    minute: int = Field(sa_column=Column(BigInteger, primary_key=True))
    buy: float = Field(
        default=0, sa_column=Column(Float, nullable=False, server_default="0")
    )
    sell: float = Field(
        default=0, sa_column=Column(Float, nullable=False, server_default="0")
    )
    multiplier: float
    covered: bool = False
    last_trade_ns: int = Field(
        default=0, sa_column=Column(BigInteger, nullable=False, server_default="0")
    )
    # Written with every checkpoint: the minute's late-arrival window had passed.
    finalized: bool = False
    updated_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )
