from typing import ClassVar

from pybinbot import BinanceKlineIntervals, Position
from pybinbot.strategy.price_crossings import price_crossings_six_hours

from streaming.strategies.base import (
    LifecycleContext,
    LifecycleExitIntent,
    LifecycleExitKind,
    LifecycleParameterUpdate,
    LifecyclePolicy,
    LifecycleSignal,
)
from streaming.strategies.default import DefaultLifecycleStrategy


class TopGainerShortLifecycleStrategy(DefaultLifecycleStrategy):
    """Manage an open top-gainer short with standard protection.

    After six hours from entry, market-close positions with at least three
    current-price crossings over six hours. Standard protection stays active
    throughout the holding period; entry eligibility belongs to binquant.
    """

    algorithm_names = frozenset({"top_gainer_short"})
    MAX_STOP_LOSS = 2.5
    PRICE_CROSSING_EXIT_THRESHOLD = 3
    MIN_CROSSING_EXIT_HOLD_MS = 6 * 60 * 60 * 1000
    # Structural trailing only applies to positions opened after the
    # 2026-11-01 16:00 UTC rollout boundary.
    STRUCTURAL_TRAIL_MIN_ENTRY_TIMESTAMP_MS = 1_793_548_800_000
    candlestick_interval: ClassVar[BinanceKlineIntervals | None] = (
        BinanceKlineIntervals.fifteen_minutes
    )
    policy = LifecyclePolicy(
        low_price_stop_floor_pct=None,
        recovery_enabled=False,
        stale_position_close_enabled=False,
        strategy_exit_before_sizing=True,
    )

    def signal(self, context: LifecycleContext) -> LifecycleSignal:
        opening_timestamp = context.bot.deal.opening_timestamp
        if (
            opening_timestamp > 0
            and context.now_ms - opening_timestamp >= self.MIN_CROSSING_EXIT_HOLD_MS
        ):
            crossings = price_crossings_six_hours(
                context.df,
                context.current_price,
                now_ms=context.now_ms,
                interval_ms=context.interval_ms,
            )
            if (
                crossings is not None
                and crossings >= self.PRICE_CROSSING_EXIT_THRESHOLD
            ):
                return LifecycleSignal(
                    exit_intent=LifecycleExitIntent(
                        kind=LifecycleExitKind.algorithmic_close,
                        market_only=True,
                        log_message=(
                            f"[top_gainer_short] {crossings} current-price crossings "
                            "in the last six hours after at least six hours open; "
                            "market-closing the full position."
                        ),
                    )
                )
        bot = context.bot
        structural_protection = (
            bot.deal.opening_timestamp >= self.STRUCTURAL_TRAIL_MIN_ENTRY_TIMESTAMP_MS
        )
        default_signal = (
            LifecycleSignal() if structural_protection else super().signal(context)
        )
        if (
            default_signal.parameter_update is None
            and bot.stop_loss > self.MAX_STOP_LOSS
        ):
            return LifecycleSignal(
                parameter_update=LifecycleParameterUpdate(
                    stop_loss=self.MAX_STOP_LOSS,
                    trailing_profit=bot.trailing_profit,
                    trailing_deviation=bot.trailing_deviation,
                ),
                log_messages=(
                    f"[top_gainer_short] Tightening stop loss from {bot.stop_loss}% "
                    f"to the {self.MAX_STOP_LOSS}% maximum.",
                ),
            )
        if (
            default_signal.parameter_update is not None
            or bot.position != Position.short
            or not bot.trailing
            or bot.deal.opening_price <= 0
            or bot.deal.opening_timestamp < self.STRUCTURAL_TRAIL_MIN_ENTRY_TIMESTAMP_MS
            or context.current_price <= 0
        ):
            return default_signal

        protection = context.swing_protection
        if protection is None:
            return default_signal
        stop_price = protection.stop_price
        current_stop = (
            bot.deal.trailing_stop_loss_price
            if bot.deal.trailing_stop_loss_price > 0
            else bot.deal.stop_loss_price
        )
        if (
            stop_price <= context.current_price
            or stop_price >= bot.deal.opening_price
            or (current_stop > 0 and stop_price >= current_stop)
            or protection.swing_open_time_ms <= bot.deal.opening_timestamp
            or not 0
            <= context.now_ms - protection.swing_open_time_ms
            <= 3 * 60 * 60 * 1000
            or not 0.5
            <= protection.distance_pct
            <= min(2.5, bot.trailing_profit - 0.35)
        ):
            return default_signal
        return LifecycleSignal(
            parameter_update=LifecycleParameterUpdate(
                stop_loss=bot.stop_loss,
                trailing_profit=bot.trailing_profit,
                trailing_deviation=protection.distance_pct,
                trailing_stop_price=stop_price,
            ),
            log_messages=(
                f"[top_gainer_short] Tightening the full-position trailing stop "
                f"to {stop_price} on a confirmed {protection.interval_minutes}m "
                f"swing at {protection.swing_open_time_ms}, with "
                f"{protection.distance_pct:.4f}% deviation; maximum swing age three hours.",
            ),
        )
