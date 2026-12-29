from time import time
from typing import Optional
from sqlalchemy import Enum
from sqlmodel import Field, SQLModel
from pybinbot import (
    ExchangeId,
    CloseConditions,
)
from pybinbot.shared.enums import AutotradeSettingsDocument


class SettingsDocument(SQLModel):
    """
    Base model for autotrade settings, shared by the live settings
    (AutotradeTable) and the paper trading settings (PaperAutotradeTable).
    Each table holds one row, keyed by AutotradeSettingsDocument.settings.
    """

    autotrade: bool = Field(default=False)
    updated_at: float = Field(default=time() * 1000)
    # Assuming 10 units of fiat is the minimum, adding a bit more to avoid MIN_NOTIONAL fail
    base_order_size: float = Field(default=15)
    trailing: bool = Field(default=False)
    trailing_deviation: float = Field(default=3)
    trailing_profit: float = Field(default=2.4)
    stop_loss: float = Field(default=0)
    take_profit: float = Field(default=2.3)
    fiat: str = Field(default="USDT")
    max_request: int = Field(default=950)
    telegram_signals: bool = Field(default=True)
    max_active_autotrade_bots: int = Field(default=1)
    grid_allocation_pct: float = Field(default=1.0)
    grid_cash_reserve_pct: float = Field(default=0.0)
    grid_total_margin: float = Field(default=1.0)
    grid_level_count: int = Field(default=3)
    grid_max_active_ladders: int = Field(default=3)
    max_margin_per_ladder_pct: float = Field(default=0.25)
    enable_grid_ladders: bool = Field(
        default=False,
        description="Master switch for the grid-ladder strategy; off by default",
    )
    autoswitch: bool = Field(
        default=True,
        description="Automatically switch between long bot or short bot based on stop loss through bot recovery_params",
    )
    exchange_id: ExchangeId = Field(
        default=ExchangeId.KUCOIN,
        description="Exchange where autotrade bots will operate",
    )
    id: Optional[str] = Field(
        default=AutotradeSettingsDocument.settings,
        primary_key=True,
        nullable=False,
        unique=True,
    )
    close_condition: CloseConditions = Field(
        default=CloseConditions.timestamp,
        sa_type=Enum(CloseConditions),
        nullable=True,
    )

    model_config = {
        "from_attributes": True,
        "use_enum_values": True,
        "json_schema_extra": {
            "description": "Autotrade global settings used by Binquant",
            "examples": [
                {
                    "autotrade": True,
                    "base_order_size": 15,
                    "trailing": False,
                    "trailing_deviation": 3,
                    "trailing_profit": 2.4,
                    "stop_loss": 0,
                    "take_profit": 2.3,
                    "fiat": "USDT",
                    "max_request": 950,
                    "telegram_signals": True,
                    "max_active_autotrade_bots": 1,
                    "close_condition": "timestamp",
                    "exchange_id": "kucoin",
                }
            ],
        },
    }


class AutotradeTable(SettingsDocument, table=True):
    """
    Generic settings for bots that set parameters for autotrading

    Bots will be triggered by signals
    and they will trade using these settings when applicable
    """

    __tablename__ = "autotrade"


class PaperAutotradeTable(SettingsDocument, table=True):
    """
    Autotrade settings of paper trading bots, kept apart from the live
    settings, for example their own base_order_size and
    max_active_autotrade_bots.
    """

    __tablename__ = "paper_autotrade"
