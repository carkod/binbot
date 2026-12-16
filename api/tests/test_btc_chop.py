"""BTC vertical-chop measurements and the cached chart endpoint."""

from unittest.mock import patch

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.charts.btc_chop import (
    ATR_WARMUP_BARS,
    CANDLE_MS,
    PERCENTILE_BARS,
    IncompleteCandles,
    btc_chop_series,
    chop_points,
    count_crossings,
)
from api.charts.routes import charts_blueprint
from api.user.services.auth import get_current_user

CALM_BARS = ATR_WARMUP_BARS + PERCENTILE_BARS


def candles(closes: list[float], spread: float) -> list[list]:
    """KuCoin rows [open_time_ms, open, high, low, close, volume], oldest first."""
    return [
        [index * CANDLE_MS, close, close + spread, close - spread, close, 1]
        for index, close in enumerate(closes)
    ]


def calm_then(
    segment: list[float],
    spread: float,
    history_swing: float = 0.01,
    history_spread: float = 0.02,
) -> list[list]:
    history = [
        100 + (history_swing if index % 2 else -history_swing)
        for index in range(CALM_BARS)
    ]
    rows = candles(history, history_spread) + candles(segment, spread)
    for index, row in enumerate(rows):
        row[0] = index * CANDLE_MS
    return rows


def test_crossings_count_only_moves_beyond_the_midpoint_buffer():
    closes = np.array([101.0, 100.4, 99.0, 99.7, 101.5, 98.0])
    # 100.4 and 99.7 sit inside the ±0.5 buffer and are not reversals.
    assert count_crossings(closes, midpoint=100, buffer=0.5) == 3
    assert count_crossings(closes, midpoint=100, buffer=2) == 0


def test_volatile_reversals_flag_chop_only_from_the_second_raw_bar():
    swings = [102.0 if index % 4 < 2 else 98.0 for index in range(40)]
    points = chop_points(calm_then(swings, spread=2.5), count=40)
    first_raw = next(index for index, point in enumerate(points) if point["raw_chop"])
    assert points[first_raw]["crossings"] >= 3
    assert points[first_raw]["efficiency"] <= 0.25
    assert points[first_raw]["atr_percentile"] >= 70
    assert not points[first_raw]["chop"]
    assert points[first_raw + 1]["raw_chop"] and points[first_raw + 1]["chop"]


def test_volatile_directional_impulse_is_not_chop():
    trend = [100 + 1.5 * index for index in range(40)]
    points = chop_points(calm_then(trend, spread=2.5), count=40)
    assert points[-1]["atr_percentile"] >= 70
    assert points[-1]["efficiency"] == pytest.approx(1)
    assert not any(point["raw_chop"] for point in points)


def test_quiet_range_reversals_without_large_atr_are_not_chop():
    swings = [100.05 if index % 4 < 2 else 99.95 for index in range(80)]
    rows = calm_then(swings, spread=0.02, history_swing=1, history_spread=1.5)
    points = chop_points(rows, count=40)
    assert points[-1]["crossings"] >= 3
    assert points[-1]["atr_percentile"] < 70
    assert not any(point["raw_chop"] for point in points)


def test_missing_or_non_contiguous_candles_are_rejected_not_estimated():
    rows = calm_then([100.0] * 10, spread=0.02)
    with pytest.raises(IncompleteCandles):
        chop_points(rows[:-1], count=10)
    del rows[CALM_BARS // 2]
    with pytest.raises(IncompleteCandles):
        chop_points(rows, count=9)


def test_series_is_fetched_once_per_completed_candle_and_failures_are_not_cached():
    swings = [102.0 if index % 4 < 2 else 98.0 for index in range(673)]
    rows = calm_then(swings, spread=2.5)
    boundary_ms = 50_000 * CANDLE_MS
    with patch(
        "api.charts.btc_chop.KucoinFutures.get_completed_klines",
        side_effect=[RuntimeError, rows, rows],
    ) as fetch:
        with pytest.raises(RuntimeError):
            btc_chop_series(boundary_ms)
        first = btc_chop_series(boundary_ms)
        assert btc_chop_series(boundary_ms + CANDLE_MS - 1) is first
        assert fetch.call_count == 2
        btc_chop_series(boundary_ms + CANDLE_MS)
        assert fetch.call_count == 3
    assert len(first) == 672


def chop_client() -> TestClient:
    app = FastAPI()
    app.include_router(charts_blueprint, prefix="/charts")
    app.dependency_overrides[get_current_user] = lambda: None
    return TestClient(app)


def test_route_returns_requested_bars_with_thresholds():
    points = chop_points(
        calm_then([102 if i % 4 < 2 else 98 for i in range(672)], 2.5), 672
    )
    with patch("api.charts.routes.btc_chop_series", return_value=points):
        response = chop_client().get("/charts/btc-chop?limit=96")
    assert response.status_code == 200
    body = response.json()
    assert len(body["data"]) == 96
    assert body["as_of"] == body["data"][-1]["timestamp"]
    assert body["thresholds"]["min_crossings"] == 3
    assert body["thresholds"]["persistence_bars"] == 2


def test_route_reports_unavailable_candles_and_validates_limit():
    client = chop_client()
    with patch(
        "api.charts.routes.btc_chop_series",
        side_effect=IncompleteCandles("Expected 3653 continuous 15m candles, got 3652"),
    ):
        response = client.get("/charts/btc-chop")
    assert response.status_code == 503
    assert "3652" in response.json()["detail"]
    for limit in ("0", "673", "bad"):
        assert client.get(f"/charts/btc-chop?limit={limit}").status_code == 422
