from datetime import date, datetime

from sqlalchemy import JSON, Column, Date, DateTime
from sqlmodel import Field, SQLModel

from api.tools.utils import utc_now


class WeeklyReportTable(SQLModel, table=True):
    """
    One row per weekly research report. Scalar report metadata gets its own
    columns; the nested sections are stored as JSON exactly as validated by
    `api.charts.models.WeeklyReport`.
    """

    __tablename__ = "weekly_report_table"

    id: int | None = Field(default=None, primary_key=True)
    report_date: date = Field(
        sa_column=Column(Date, nullable=False, unique=True, index=True)
    )
    exchange: str = Field(nullable=False, max_length=64)
    contract_type: str = Field(nullable=False, max_length=64)
    currency: str = Field(nullable=False, max_length=16)
    minimum_24h_turnover_usd: float = Field(nullable=False)
    notes: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    assets: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    week_over_week: dict | None = Field(default=None, sa_column=Column(JSON))
    concentration_flags: list = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False)
    )
    valuation_context: dict | None = Field(default=None, sa_column=Column(JSON))
    data_limitations: list = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False)
    )
    created_at: datetime = Field(
        default_factory=utc_now,
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=utc_now,
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )
