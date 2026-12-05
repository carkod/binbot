from dataclasses import replace
import types
from time import time
from typing import Any, cast
from unittest.mock import Mock

import pytest
from pandas import DataFrame
from pybinbot import (
    BinanceKlineIntervals,
    BotModel,
    DealModel,
    ExchangeId,
    KucoinKlineIntervals,
    MarketBreadthSeries,
    MarketType,
    Position,
)
from pybinbot.models.deal import PositionSizeOrder
from pybinbot.strategy.swing_protection import SwingProtection

from streaming.base import BaseStreaming
from streaming.context_evaluator import LifecycleContextEvaluator, LifecycleEvaluation
from streaming.lifecycle import Lifecycle
from streaming.strategies.base import LifecycleContext, LifecycleExitKind
from streaming.strategies.top_gainer_short import TopGainerShortLifecycleStrategy

INTERVAL_MS = 15 * 60 * 1000


def _candles(count: int = 220, *, start: int = 1_800_000_000_000) -> list:
    return [
        [
            start + index * INTERVAL_MS,
            100.0,
            102.0,
            98.0,
            100.0,
            1.0,
            start + (index + 1) * INTERVAL_MS - 1,
        ]
        for index in range(count)
    ]


def _context(
    *,
    name: str = "another_strategy",
    position: Position = Position.long,
    stop_loss: float = 2.0,
    klines: list | None = None,
    completed_candles: list | None = None,
    opening_timestamp: int = 0,
    current_price: float = 100.0,
    bb_metrics: tuple[float, float] | None = (2.0, 1.5),
    bot_profit: float = 0.0,
    btc_df: DataFrame | None = None,
    market_breadth: MarketBreadthSeries | None = None,
    now_ms: int | None = None,
) -> LifecycleContext:
    bot = BotModel(
        pair="BEATUSDTM",
        name=name,
        market_type=MarketType.FUTURES,
        position=position,
        stop_loss=stop_loss,
        trailing=True,
        trailing_profit=2.0,
        trailing_deviation=1.0,
        deal=DealModel(
            opening_price=100.0,
            opening_timestamp=opening_timestamp,
        ),
    )
    bot.position = position
    rows = klines or _candles()
    return LifecycleContext(
        bot=bot,
        current_price=current_price,
        interval_ms=INTERVAL_MS,
        now_ms=now_ms if now_ms is not None else int(time() * 1000),
        klines=rows,
        completed_candles=completed_candles or rows,
        df=DataFrame([{"high": 102.0, "low": 98.0}]),
        btc_df=btc_df if btc_df is not None else DataFrame(),
        bb_metrics=bb_metrics,
        bot_profit=bot_profit,
        market_breadth=market_breadth,
    )


def test_top_gainer_short_uses_shared_protection_without_parameter_changes() -> None:
    context = _context(
        name="top_gainer_short",
        position=Position.short,
    )

    signal = TopGainerShortLifecycleStrategy().signal(context)

    assert signal.exit_intent is None
    assert signal.parameter_update is None
    assert TopGainerShortLifecycleStrategy.policy.low_price_stop_floor_pct is None
    assert TopGainerShortLifecycleStrategy.policy.recovery_enabled is False


pytest.mark.parametrize("stop_loss", [2.6, 4.0])


@pytest.mark.parametrize("stop_loss", [2.6, 4.0])
def test_top_gainer_short_tightens_existing_stop_to_maximum(stop_loss) -> None:
    context = _context(
        name="top_gainer_short", position=Position.short, stop_loss=stop_loss
    )

    signal = TopGainerShortLifecycleStrategy().signal(context)

    assert signal.parameter_update is not None
    assert signal.parameter_update.stop_loss == 2.5
    assert signal.parameter_update.trailing_profit == context.bot.trailing_profit
    assert signal.parameter_update.trailing_deviation == context.bot.trailing_deviation
    assert signal.parameter_update.allow_stop_loss_widening is False


pytest.mark.parametrize("stop_loss", [0.0, 2.0, 2.5])


@pytest.mark.parametrize("stop_loss", [0.0, 2.0, 2.5])
def test_top_gainer_short_preserves_stops_within_maximum(stop_loss) -> None:
    context = _context(
        name="top_gainer_short", position=Position.short, stop_loss=stop_loss
    )

    assert TopGainerShortLifecycleStrategy().signal(context).parameter_update is None


def test_top_gainer_short_lifecycle_uses_15m_candles_when_default_is_5m() -> None:
    lifecycle = cast(Any, Lifecycle.__new__(Lifecycle))
    lifecycle.execution = types.SimpleNamespace(
        active_bot=_context(name="top_gainer_short").bot
    )
    lifecycle.base_streaming = types.SimpleNamespace(
        binance_interval=BinanceKlineIntervals.five_minutes,
        exchange=ExchangeId.KUCOIN,
    )
    lifecycle.context_evaluator = LifecycleContextEvaluator()

    market_interval, benchmark_interval = lifecycle.lifecycle_candle_intervals()

    assert market_interval == KucoinKlineIntervals.FIFTEEN_MINUTES
    assert benchmark_interval == BinanceKlineIntervals.fifteen_minutes


def _confirmed_lower_high_context() -> LifecycleContext:
    candles = _candles(count=40, start=1_793_550_000_000)
    now_ms = candles[-1][6] + 1
    context = _context(
        name="top_gainer_short",
        position=Position.short,
        klines=candles,
        completed_candles=candles,
        current_price=95.0,
        opening_timestamp=candles[32][0],
        now_ms=now_ms,
    )
    context.bot.deal.stop_loss_price = 102.0
    context.bot.trailing_deviation = 4.5
    context.bot.trailing_profit = 4.5
    return replace(
        context,
        price_precision=2,
        swing_protection=SwingProtection(
            interval_minutes=5,
            swing_open_time_ms=now_ms - 15 * 60000,
            confirmation_time_ms=now_ms - 1,
            stop_price=97.0,
            distance_pct=(97 / 95 - 1) * 100,
            candle_range_pct=1.0,
        ),
    )


def test_top_gainer_short_arms_native_trail_at_recent_refined_swing() -> None:
    context = _confirmed_lower_high_context()
    signal = TopGainerShortLifecycleStrategy().signal(context)
    assert signal.parameter_update is not None
    assert signal.parameter_update.trailing_stop_price == 97.0
    assert signal.parameter_update.trailing_deviation == pytest.approx(
        (97 / 95 - 1) * 100
    )
    assert signal.parameter_update.trailing_profit == 4.5
    assert not signal.parameter_update.allow_stop_loss_widening


pytest.mark.parametrize("stop", [100.0, 102.0, 94.0])


@pytest.mark.parametrize("stop", [100.0, 102.0, 94.0])
def test_refined_trail_must_be_profitable_and_on_the_protective_side(stop):
    context = _confirmed_lower_high_context()
    assert context.swing_protection is not None
    candidate = replace(context.swing_protection, stop_price=stop)
    assert (
        TopGainerShortLifecycleStrategy()
        .signal(replace(context, swing_protection=candidate))
        .parameter_update
        is None
    )


def test_refined_swing_never_loosens_an_existing_trail():
    context = _confirmed_lower_high_context()
    context.bot.deal.trailing_stop_loss_price = 96.0
    assert TopGainerShortLifecycleStrategy().signal(context).parameter_update is None


pytest.mark.parametrize("problem", ["missing", "old", "before_entry", "too_wide"])


@pytest.mark.parametrize("problem", ["missing", "old", "before_entry", "too_wide"])
def test_missing_or_unsafe_refined_swing_keeps_existing_protection(problem):
    context = _confirmed_lower_high_context()
    candidate = context.swing_protection
    assert candidate is not None
    if problem == "missing":
        candidate = None
    elif problem == "old":
        candidate = replace(candidate, swing_open_time_ms=context.now_ms - 10800001)
    elif problem == "before_entry":
        candidate = replace(
            candidate, swing_open_time_ms=context.bot.deal.opening_timestamp
        )
    else:
        candidate = replace(candidate, distance_pct=3.1)
    assert (
        TopGainerShortLifecycleStrategy()
        .signal(replace(context, swing_protection=candidate))
        .parameter_update
        is None
    )


def test_top_gainer_short_keeps_existing_positions_on_their_original_stop_policy():
    context = _confirmed_lower_high_context()
    context.bot.deal.opening_timestamp = (
        TopGainerShortLifecycleStrategy.STRUCTURAL_TRAIL_MIN_ENTRY_TIMESTAMP_MS - 1
    )
    assert TopGainerShortLifecycleStrategy().signal(context).parameter_update is None


def test_top_gainer_short_places_refined_stop_through_native_exchange_path():
    context = _confirmed_lower_high_context()
    signal = TopGainerShortLifecycleStrategy().signal(context)
    place = Mock()
    save = Mock()
    update = Mock(return_value=context.bot)
    lifecycle = cast(Any, Lifecycle.__new__(Lifecycle))
    lifecycle.execution = types.SimpleNamespace(
        active_bot=context.bot,
        update_parameters=update,
        place_trailing_stop_loss=place,
        controller=types.SimpleNamespace(save=save),
    )
    lifecycle._apply_strategy_signal(
        LifecycleEvaluation(
            policy=TopGainerShortLifecycleStrategy.policy, signal=signal
        )
    )
    assert context.bot.deal.trailing_stop_loss_price == 97.0
    update.assert_called_once_with(allow_stop_loss_widening=False)
    place.assert_called_once_with()
    save.assert_called_once_with(
        context.bot, configuration_fields={"trailing_deviation"}
    )


def _crossing_context(crossings: int) -> LifecycleContext:
    now_ms = 1_800_000_000_000 // INTERVAL_MS * INTERVAL_MS + 30_000
    start = now_ms // INTERVAL_MS * INTERVAL_MS - 24 * INTERVAL_MS
    frame = DataFrame(
        [
            {
                "open_time": start + i * INTERVAL_MS,
                "close_time": start + (i + 1) * INTERVAL_MS - 1,
                "close": 99.0 if (i * (crossings + 1) // 24) % 2 == 0 else 101.0,
                "high": 99.0 if (i * (crossings + 1) // 24) % 2 == 0 else 101.0,
                "low": 99.0 if (i * (crossings + 1) // 24) % 2 == 0 else 101.0,
            }
            for i in range(24)
        ]
    )
    context = _context(
        name="top_gainer_short",
        position=Position.short,
        now_ms=now_ms,
        opening_timestamp=now_ms
        - TopGainerShortLifecycleStrategy.MIN_CROSSING_EXIT_HOLD_MS,
    )
    return replace(context, df=frame)


pytest.mark.parametrize("elapsed_ms", [None, 60_000, 6 * 60 * 60 * 1000 - 1])


@pytest.mark.parametrize("elapsed_ms", [None, 60_000, 6 * 60 * 60 * 1000 - 1])
def test_top_gainer_short_crossing_exit_waits_six_elapsed_hours(elapsed_ms):
    context = _crossing_context(3)
    context.bot.deal.opening_timestamp = (
        0 if elapsed_ms is None else context.now_ms - elapsed_ms
    )

    signal = TopGainerShortLifecycleStrategy().signal(context)

    assert signal.exit_intent is None


pytest.mark.parametrize("crossings", [0, 1, 2, 3, 4, 23])


@pytest.mark.parametrize("crossings", [0, 1, 2, 3, 4, 23])
def test_top_gainer_short_market_exits_at_three_crossings_in_rolling_six_hours(
    crossings,
):
    context = _crossing_context(crossings)
    signal = TopGainerShortLifecycleStrategy().signal(context)
    if crossings < 3:
        assert signal.exit_intent is None
    else:
        assert signal.exit_intent is not None
        assert signal.exit_intent.kind == LifecycleExitKind.algorithmic_close
        assert signal.exit_intent.market_only
        assert f"{crossings} current-price crossings" in signal.exit_intent.log_message
        assert signal.parameter_update is None


pytest.mark.parametrize("wick_count", [2, 3])


@pytest.mark.parametrize("wick_count", [2, 3])
def test_top_gainer_short_chop_exit_counts_wicks_with_all_closes_on_one_side(
    wick_count,
):
    context = _crossing_context(0)
    frame = context.df.copy()
    frame.loc[frame.index[-wick_count:], "high"] = 101.0

    signal = TopGainerShortLifecycleStrategy().signal(replace(context, df=frame))

    if wick_count < 3:
        assert signal.exit_intent is None
    else:
        assert signal.exit_intent is not None
        assert signal.exit_intent.kind == LifecycleExitKind.algorithmic_close
        assert signal.exit_intent.market_only


pytest.mark.parametrize("case", ["gap", "stale", "nan", "missing_columns"])


@pytest.mark.parametrize("case", ["gap", "stale", "nan", "missing_columns"])
def test_top_gainer_short_does_not_invent_crossings_from_invalid_history(case):
    context = _crossing_context(3)
    frame = context.df
    if case == "gap":
        frame = frame.drop(index=10)
    elif case == "stale":
        frame = frame.iloc[:-1]
    elif case == "nan":
        frame.loc[10, "close"] = float("nan")
    else:
        frame = frame.drop(columns=["close_time"])
    assert (
        TopGainerShortLifecycleStrategy().signal(replace(context, df=frame)).exit_intent
        is None
    )


pytest.mark.parametrize("dynamic_sizing", [False, True])


@pytest.mark.parametrize("dynamic_sizing", [False, True])
def test_chop_market_exit_precedes_pending_sizing_and_trailing_increases(
    monkeypatch, dynamic_sizing
):
    from unittest.mock import Mock
    from pybinbot import Status

    context = _crossing_context(3)
    bot = context.bot
    bot.status = Status.active
    bot.dynamic_position_sizing = dynamic_sizing
    bot.take_profit = 4.5
    bot.deal.stop_loss_price = 105
    bot.deal.trailing_profit_price = 100
    bot.deal.position_size_order = PositionSizeOrder(
        client_oid="pending-before-chop-exit",
        reducing=False,
        quantity_before=30,
        entry_price_before=100,
        requested_qty=7,
        signal_price=95,
    )
    close = Mock(return_value=bot)
    native = Mock()
    api = Mock()
    execution = types.SimpleNamespace(
        active_bot=bot,
        awaiting_close_confirmation=lambda: False,
        price_precision=2,
        _direction_multiplier=lambda: -1,
        controller=types.SimpleNamespace(save=Mock(), update_logs=Mock()),
        kucoin_futures_api=api,
        close_all=close,
        place_trailing_stop_loss=native,
    )
    lifecycle = Lifecycle(
        cast(Any, execution),
        cast(
            BaseStreaming,
            types.SimpleNamespace(interval=BinanceKlineIntervals.fifteen_minutes),
        ),
    )
    lifecycle.klines = []
    lifecycle.df = context.df
    monkeypatch.setattr(
        lifecycle,
        "_evaluate_strategy",
        lambda **kwargs: LifecycleContextEvaluator().evaluate(context),
    )
    assert lifecycle.exit(100) is bot
    close.assert_called_once_with(algorithmic_close=True, market_only=True)
    api.futures_order_api.get_order_by_client_oid.assert_not_called()
    api.futures_order_api.add_order.assert_not_called()
    native.assert_not_called()
