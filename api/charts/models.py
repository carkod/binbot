import datetime
from pydantic import BaseModel, ConfigDict, Field
from pybinbot import StandardResponse


class TopMoverEntry(BaseModel):
    symbol: str
    price_change_percent: float
    last_price: float | None = None
    turnover_24h: float | None = None


class GainersLosersSnapshot(BaseModel):
    source: str
    recorded_at: datetime.datetime
    top_gainers: list[TopMoverEntry]
    top_losers: list[TopMoverEntry]


class GainersLosersSeriesResponse(StandardResponse):
    data: list[GainersLosersSnapshot]


class GainersLosersAggregatePoint(BaseModel):
    timestamp: datetime.datetime
    gainer_magnitude: float
    loser_magnitude: float
    advancers: int
    decliners: int


class GainersLosersAggregateResponse(StandardResponse):
    data: list[GainersLosersAggregatePoint]


class FastestMoverEntry(BaseModel):
    symbol: str
    price_change_1h_percent: float
    price_change_3h_percent: float | None = None
    price_change_percent: float
    last_price: float
    turnover_24h: float


class FastestMoversSnapshot(BaseModel):
    source: str
    recorded_at: datetime.datetime | None
    comparison_at: datetime.datetime | None
    gainers: list[FastestMoverEntry]
    losers: list[FastestMoverEntry]


class FastestMoversResponse(StandardResponse):
    data: FastestMoversSnapshot


class FuturesMarketActivityEntry(BaseModel):
    """One contract at the latest 15m boundary. A metric is null when its
    stored window has a gap."""

    symbol: str
    candle_price_change: float | None = Field(
        default=None, description="Close versus open of the latest 15m candle, %"
    )
    turnover_15m: float | None = Field(
        default=None, description="USDT turnover of the latest closed 15m candle"
    )
    turnover_baseline: float | None = Field(
        default=None, description="Mean USDT turnover of the 96 candles before it"
    )
    relative_turnover: float | None = Field(
        default=None, description="turnover_15m divided by turnover_baseline"
    )
    open_interest: float | None = Field(
        default=None, description="Open interest in contracts at the boundary"
    )
    oi_growth_15m: float | None = None
    oi_acceleration_15m: float | None = Field(
        default=None,
        description="15m OI growth minus the previous 15m growth, percentage points",
    )
    oi_growth_1h: float | None = None
    oi_acceleration_1h: float | None = Field(
        default=None,
        description="1h OI growth minus the previous 1h growth, percentage points",
    )


class FuturesMarketActivity(BaseModel):
    as_of: datetime.datetime | None = Field(
        description="15m boundary at which the latest candle closed"
    )
    symbols: list[FuturesMarketActivityEntry]


class FuturesMarketActivityResponse(StandardResponse):
    data: FuturesMarketActivity


class MarketBreadthSample(BaseModel):
    """
    Ingest payload for one market-breadth sample before it is mapped to the
    database column names.
    """

    timestamp: datetime.datetime
    source: str
    advancers: int
    decliners: int
    market_breadth: float
    avg_gain: float
    avg_loss: float
    total_volume: float
    strength_index: float


class BtcChopPoint(BaseModel):
    timestamp: datetime.datetime
    close: float
    crossings: int
    efficiency: float | None
    atr_pct: float
    atr_percentile: float
    change_6h_pct: float
    raw_chop: bool
    chop: bool


class BtcChopThresholds(BaseModel):
    window_bars: int
    min_crossings: int
    max_efficiency: float
    min_atr_percentile: float
    crossing_buffer_atr: float
    percentile_bars: int
    persistence_bars: int


class BtcChopResponse(BaseModel):
    symbol: str
    interval: str
    as_of: datetime.datetime
    thresholds: BtcChopThresholds
    data: list[BtcChopPoint]


class CvdPoint(BaseModel):
    timestamp: datetime.datetime
    buy: float | None
    sell: float | None
    cvd: float | None
    expected_symbols: int | None
    covered_symbols: int
    observed_minutes: int
    complete: bool
    gap: bool
    current: bool
    universe_changed: bool


class CvdSymbolResponse(BaseModel):
    source: str
    symbol: str
    data: list[CvdPoint]
    reset_at: datetime.datetime
    updated_at: datetime.datetime | None
    stale: bool
    partial: bool


class WeeklyReportModel(BaseModel):
    """
    Reject fields outside the agreed shape, so a changed report generator
    fails loudly instead of losing data silently.
    """

    model_config = ConfigDict(extra="forbid")


class WeeklyReportFutures(WeeklyReportModel):
    turnover_24h_usd: float
    open_interest_usd: float
    funding_rate_pct: float = Field(
        description="Percent per funding interval, not annualised: 0.003 means 0.003%."
    )
    funding_status: str = Field(description="reported|settled")
    funding_settled_at_utc: datetime.datetime | None = None
    observed_basis_pct: float | None = None
    risk_note: str | None = None


class WeeklyReportValuationScenario(WeeklyReportModel):
    circulating_market_cap: float
    fdv: float


class WeeklyReportAsset(WeeklyReportModel):
    rank: int = Field(ge=1)
    category: str = Field(description="stronger_candidate|very_speculative")
    name: str
    ticker: str
    contract_symbol: str = Field(description="KuCoin futures contract, e.g. CAKEUSDTM")
    trading_status: str
    spot_price_usd: float
    circulating_market_cap_usd: float
    fdv_usd: float
    fdv_basis: str
    circulating_pct_of_total_supply: float
    circulating_pct_of_max_supply: float | None = None
    verdict: str
    holding_horizon_years: tuple[float, float]
    favourable_upside_multiple: tuple[float, float]
    thesis: str
    recent_development: str
    catalyst: str
    principal_risks: list[str] = Field(default_factory=list)
    upcoming_unlocks: str
    futures: WeeklyReportFutures
    valuation_scenarios_usd_bn: dict[str, WeeklyReportValuationScenario] = Field(
        default_factory=dict,
        description="Keyed by multiple, e.g. 3x, 5x, 10x; values in USD billions.",
    )


class WeeklyReportVerdictChange(WeeklyReportModel):
    ticker: str
    previous_verdict: str
    verdict: str
    reason: str | None = None


class WeeklyReportWeekOverWeek(WeeklyReportModel):
    comparison_date: datetime.date
    additions: list[str] = Field(default_factory=list)
    removals: list[str] = Field(default_factory=list)
    removals_due_to_futures_eligibility_or_liquidity: list[str] = Field(
        default_factory=list
    )
    verdict_changes: list[WeeklyReportVerdictChange] = Field(default_factory=list)
    thesis_updates: dict[str, str] = Field(
        default_factory=dict, description="Keyed by ticker."
    )


class WeeklyReportValuationContext(WeeklyReportModel):
    circulating_scenarios_hold_supply_constant: bool
    comparables_usd_bn: dict[str, float] = Field(default_factory=dict)
    interpretation: str


class WeeklyReport(WeeklyReportModel):
    """Weekly KuCoin futures research shortlist, one per report date."""

    report_date: datetime.date
    exchange: str
    contract_type: str
    currency: str
    minimum_24h_turnover_usd: float
    notes: list[str] = Field(default_factory=list)
    assets: list[WeeklyReportAsset]
    week_over_week: WeeklyReportWeekOverWeek | None = None
    concentration_flags: list[str] = Field(default_factory=list)
    valuation_context: WeeklyReportValuationContext | None = None
    data_limitations: list[str] = Field(default_factory=list)


class StoredWeeklyReport(WeeklyReport):
    model_config = ConfigDict(extra="ignore")

    id: int
    created_at: datetime.datetime
    updated_at: datetime.datetime


class WeeklyReportResponse(StandardResponse):
    data: StoredWeeklyReport
