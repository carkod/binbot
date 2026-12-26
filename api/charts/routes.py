from datetime import date
from time import time
from api.charts.btc_chop import (
    CROSSING_BUFFER_ATR,
    MAX_EFFICIENCY,
    MAX_POINTS,
    MIN_ATR_PERCENTILE,
    MIN_CROSSINGS,
    PERCENTILE_BARS,
    SYMBOL,
    WINDOW_BARS,
    IncompleteCandles,
    btc_chop_series,
)
from api.charts.models import BtcChopResponse, CvdSymbolResponse
from api.databases.crud.cvd_crud import query_cvd_symbol
from api.databases.crud.futures_market_activity_crud import (
    query_futures_market_activity,
)
from api.databases.crud.weekly_report_crud import WeeklyReportCrud
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlmodel import Session
from api.databases.crud.top_gainers_losers_series_crud import (
    TopGainersLosersSeriesCrud,
)
from api.databases.utils import get_session
from api.tools.handle_error import (
    json_response,
    json_response_error,
)
from api.charts.controllers import MarketDominationController
from api.charts.models import (
    FastestMoversResponse,
    FuturesMarketActivityResponse,
    GainersLosersAggregateResponse,
    GainersLosersSeriesResponse,
    StoredWeeklyReport,
    WeeklyReport,
    WeeklyReportResponse,
)
from pybinbot import MarketBreadthSeriesResponse, MarketType
from api.user.models.user import UserTokenData
from api.user.services.auth import get_current_user

charts_blueprint = APIRouter()


@charts_blueprint.get(
    "/futures-market-activity",
    tags=["charts"],
    summary="Relative turnover and open-interest acceleration for every stored KuCoin futures contract",
    description="""
    Reads the 15m candle turnover, candle price change and open interest that
    the market breadth cron stores just after each 15m boundary. No exchange
    calls. `as_of` is the latest stored boundary.

    `relative_turnover` is the latest closed candle's USDT turnover divided by
    the mean of the 96 candles before it. OI growth compares open interest now
    with 15m and 1h before; acceleration subtracts the growth of the equal
    window before that, in percentage points. A metric is null when any sample
    in its window is missing, so a new listing has no turnover metric for 24h.
    """,
    response_model=FuturesMarketActivityResponse,
)
def get_futures_market_activity(
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    return {
        "data": query_futures_market_activity(session),
        "message": "Successfully retrieved futures market activity.",
        "error": 0,
    }


@charts_blueprint.get(
    "/gainers-losers-aggregate",
    tags=["charts"],
    summary="Registered futures gain and loss magnitude from stored samples",
    response_model=GainersLosersAggregateResponse,
)
def get_gainers_losers_aggregate(
    limit: int = Query(default=672, ge=1, le=672),
    session: Session = Depends(get_session),
):
    try:
        data = TopGainersLosersSeriesCrud.query_aggregate_series(session, limit=limit)
        return json_response(
            {
                "data": data,
                "message": "Successfully retrieved futures gain/loss history.",
                "error": 0,
            }
        )
    except Exception as error:
        return json_response_error(f"Failed to retrieve gain/loss history: {error}")


@charts_blueprint.get(
    "/fastest_movers",
    tags=["charts"],
    summary="Fastest one-hour futures movers from stored market snapshots",
    response_model=FastestMoversResponse,
)
def get_fastest_movers(
    limit: int = Query(default=10, ge=1, le=50),
    session: Session = Depends(get_session),
):
    try:
        data = TopGainersLosersSeriesCrud(session=session).query_fastest_movers(
            limit=limit
        )
        return json_response(
            {
                "data": data,
                "message": "Successfully retrieved fastest futures movers.",
                "error": 0,
            }
        )
    except Exception as error:
        return json_response_error(f"Failed to retrieve fastest movers: {error}")


@charts_blueprint.get(
    "/market-breadth",
    tags=["charts"],
    summary="24h market breadth history for strategy consumers",
    response_model=MarketBreadthSeriesResponse,
)
def get_market_breadth(size: int = 14, session: Session = Depends(get_session)):
    try:
        data = MarketDominationController(session=session).get_market_breadth_series(
            size
        )
        if not data:
            raise HTTPException(404, detail="No market breadth data found")

        return json_response(
            {
                "data": data,
                "message": "Successfully retrieved market breadth data.",
                "error": 0,
            }
        )

    except Exception as error:
        return json_response_error(f"Failed to retrieve market breadth data: {error}")


@charts_blueprint.get(
    "/gainers-losers-series",
    tags=["charts"],
    summary="Hourly top-10 gainers/losers snapshots (no auth, freely accessible)",
    response_model=GainersLosersSeriesResponse,
)
def get_gainers_losers_series(
    limit: int = 168, session: Session = Depends(get_session)
):
    try:
        data = TopGainersLosersSeriesCrud(session=session).query_series(limit=limit)
        if not data:
            raise HTTPException(404, detail="No gainers/losers data found")

        return json_response(
            {
                "data": data,
                "message": "Successfully retrieved gainers/losers series.",
                "error": 0,
            }
        )
    except HTTPException:
        raise
    except Exception as error:
        return json_response_error(f"Failed to retrieve gainers/losers series: {error}")


@charts_blueprint.get(
    "/btc-chop",
    response_model=BtcChopResponse,
    tags=["charts"],
    summary="BTC vertical-chop regime from completed 15m candles",
    description="""
    Oldest-first XBTUSDTM 15m bars, timestamped at candle close. Each bar has
    three six-hour measurements: midpoint `crossings` (closes moving between the
    upper and lower halves of the range, beyond a 0.25 × ATR buffer),
    directional `efficiency` (net move ÷ total close-to-close travel), and the
    ATR(14) % `atr_percentile` against the trailing thirty days.

    `raw_chop` needs at least 3 crossings, efficiency ≤ 0.25 and ATR percentile
    ≥ 70. `chop` also needs the previous bar to be `raw_chop`. Computed from
    completed candles only and cached per API process until the next candle
    closes. Missing or non-contiguous candles return HTTP 503 instead of a
    partial result. Nothing is stored.
    """,
)
def get_btc_chop(
    limit: int = Query(
        default=MAX_POINTS, ge=1, le=MAX_POINTS, description="Number of 15m bars."
    ),
    _: UserTokenData = Depends(get_current_user),
):
    try:
        points = btc_chop_series(int(time() * 1000))
    except IncompleteCandles as error:
        raise HTTPException(status_code=503, detail=str(error))
    except Exception as error:
        raise HTTPException(
            status_code=503,
            detail=f"BTC candles unavailable: {type(error).__name__}",
        )
    data = points[-limit:]
    return {
        "symbol": SYMBOL,
        "interval": "15m",
        "as_of": data[-1]["timestamp"],
        "thresholds": {
            "window_bars": WINDOW_BARS,
            "min_crossings": MIN_CROSSINGS,
            "max_efficiency": MAX_EFFICIENCY,
            "min_atr_percentile": MIN_ATR_PERCENTILE,
            "crossing_buffer_atr": CROSSING_BUFFER_ATR,
            "percentile_bars": PERCENTILE_BARS,
            "persistence_bars": 2,
        },
        "data": data,
    }


@charts_blueprint.get(
    "/cvd-symbol",
    tags=["charts"],
    summary="Individual futures contract CVD from stored executions",
    description="""
    Read one contract's stored **one-minute UTC buckets**, oldest first, ending
    with the current minute. Reads the stored collector output, with no
    exchange calls. KuCoin USDTM and Hyperliquid USDCM futures are supported,
    each from its own feed; other symbols return HTTP 404. USDC notionals
    replace USDT for Hyperliquid, whose sizes are in coins.
    Historical inactive/delisted USDTM contracts remain readable
    until seven-day retention expires.

    Buy/sell values are aggressive taker USDT notionals
    (`price × contracts × multiplier`). CVD accumulates observed buy minus sell
    from zero at `reset_at`, rebasing as the selected window advances. Partial
    observations contribute; missing trades are never estimated or backfilled.
    An empty selected range returns an empty `data` list. Within a populated
    range, missing minutes have null buy/sell/CVD, unknown expected-symbol count
    and zero coverage. Covered quiet minutes have zero buy/sell.

    Expected/covered symbol counts are 1 for a recorded/covered contract.
    `complete` requires coverage and finalization; `gap` means incomplete.
    The current minute and closed minutes awaiting the two-minute late-arrival
    allowance remain partial. `universe_changed` means this contract's multiplier
    changed. Clients should break chart lines at gaps and multiplier changes.

    Coverage and `updated_at` belong to this symbol; unrelated markets cannot
    mask an outage. `stale` means no checkpoint or one older than 90 seconds.
    `partial` indicates any incomplete minute or multiplier change in the window.
    """,
    response_model=CvdSymbolResponse,
    response_description="Contract USDT notionals and rebased CVD with symbol coverage",
)
def get_cvd_symbol(
    symbol: str = Query(
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9-]+$",
        description="Case-insensitive futures contract ID, e.g. SOLUSDTM or SOLUSDCM.",
    ),
    limit: int = Query(
        default=15, ge=1, le=10080, description="Number of one-minute UTC buckets."
    ),
    market_type: MarketType = Query(default=MarketType.FUTURES),
    session: Session = Depends(get_session),
):
    if (
        market_type != MarketType.FUTURES
        or not symbol.isalnum()
        or not symbol.upper().endswith(("USDTM", "USDCM"))
    ):
        raise HTTPException(
            status_code=404,
            detail="CVD data not available: only KuCoin USDTM and Hyperliquid USDCM futures are supported",
        )
    return query_cvd_symbol(session, symbol.upper(), limit, time())


@charts_blueprint.post(
    "/weekly-report",
    tags=["charts"],
    summary="Store the weekly KuCoin futures research report (no auth)",
    description="""
    Validate and store one weekly research report. There is one report per
    `report_date`: posting the same date again replaces the stored report, so
    the scheduled job can retry or correct it. Unknown fields are rejected with
    HTTP 422.
    """,
    response_model=WeeklyReportResponse,
)
def create_weekly_report(
    payload: WeeklyReport, session: Session = Depends(get_session)
):
    row = WeeklyReportCrud(session=session).save_report(payload)
    return {
        "data": StoredWeeklyReport.model_validate(row.model_dump()),
        "message": f"Successfully stored the {payload.report_date} weekly report.",
        "error": 0,
    }


@charts_blueprint.get(
    "/weekly-report",
    tags=["charts"],
    summary="Latest weekly research report, or the one for a report date (no auth)",
    response_model=WeeklyReportResponse,
)
def get_weekly_report(
    report_date: date | None = Query(
        default=None, description="Report date (YYYY-MM-DD). Omit for the latest."
    ),
    session: Session = Depends(get_session),
):
    row = WeeklyReportCrud(session=session).get_report(report_date)
    if row is None:
        raise HTTPException(status_code=404, detail="Weekly report not found")
    return {
        "data": StoredWeeklyReport.model_validate(row.model_dump()),
        "message": "Successfully retrieved the weekly report.",
        "error": 0,
    }
