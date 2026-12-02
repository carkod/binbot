import logging
from math import ceil
from time import time
from typing import Union

from kucoin_universal_sdk.model.common import RestError
from pandas import DataFrame
from pybinbot import (
    BinanceKlineIntervals,
    BotBase,
    BotModel,
    BinbotErrors,
    Candles,
    DealType,
    EntryMode,
    OrderStatus,
    ExchangeId,
    KucoinApi,
    KucoinFutures,
    KucoinKlineIntervals,
    MarketType,
    Position,
    RecoveryParams,
    Status,
    round_numbers,
)

from api.deals.conditional_entry import ConditionalEntryClosed
from api.databases.crud.autotrade_crud import AutotradeCrud
from api.exchange_apis.kucoin.futures.entry_pricing import (
    EntryLiquidityError,
    closed_candle_atr,
)
from api.exchange_apis.kucoin.futures.futures_deal import KucoinPositionDeal
from api.exchange_apis.kucoin.futures.position_sizing import DynamicPositionSizing
from streaming.base import BaseStreaming
from streaming.context_evaluator import (
    LifecycleContextEvaluator,
    LifecycleEvaluation,
)
from streaming.futures_position import FuturesPosition
from streaming.spot_position import SpotPosition
from streaming.strategies.base import (
    LifecycleContext,
    LifecycleExitKind,
)


def calculate_trailing_stop_price(
    *,
    current_price: float,
    opening_price: float,
    trailing_deviation: float,
    direction: int,
    price_precision: int,
    floor_at_entry: bool,
) -> float:
    trailing_stop = current_price - direction * (
        current_price * (trailing_deviation / 100)
    )
    if floor_at_entry:
        trailing_stop = (
            max(trailing_stop, opening_price)
            if direction > 0
            else min(trailing_stop, opening_price)
        )
    return round_numbers(trailing_stop, price_precision)


class Lifecycle:
    """
    Position lifecycle for Kucoin futures trading.

    Previously called FuturesLongDeal, but long or short position logic is all handled within this class
    since Kucoin Futures logic allows easy isolated margin and switching positions.

    Happens after open_deal is executed
    formerly known as streaming updates
    these operations are triggered by websockets
    """

    RECOVERY_ATR_WINDOW = 14
    RECOVERY_STRUCTURE_WINDOW = 4
    RECOVERY_STOP_CAP_PCT = 6.5
    RECOVERY_STRUCTURE_ATR_BUFFER = 0.5
    RECOVERY_ATR_FLOOR_MULTIPLIER = 1.5
    RECOVERY_FALLBACK_BUFFER_PCT = 0.75
    RECOVERY_TRAILING_PROFIT_CAP_PCT = 6.0
    RECOVERY_TRAILING_MIN_GAP_PCT = 0.35
    RECOVERY_COOLDOWN_MINUTES = 240

    def __init__(
        self,
        execution: KucoinPositionDeal,
        base_streaming: BaseStreaming,
    ) -> None:
        self.execution = execution
        self.base_streaming = base_streaming
        self.api: KucoinApi | KucoinFutures
        self.klines: list | None
        self.btc_klines: list | None
        self.df = DataFrame()
        self.btc_df = DataFrame()
        self.bb_metrics: tuple[float, float] | None = None
        self.interval_ms = self.base_streaming.interval.get_ms()
        self.context_evaluator = LifecycleContextEvaluator()

    def lifecycle_candle_intervals(
        self,
    ) -> tuple[
        BinanceKlineIntervals | KucoinKlineIntervals,
        BinanceKlineIntervals,
    ]:
        strategy = self.context_evaluator.resolve(self.execution.active_bot.name)
        benchmark_interval = (
            strategy.candlestick_interval or self.base_streaming.binance_interval
        )
        if self.base_streaming.exchange == ExchangeId.KUCOIN:
            market_interval: BinanceKlineIntervals | KucoinKlineIntervals = (
                KucoinKlineIntervals(benchmark_interval.to_kucoin_interval())
            )
        else:
            market_interval = benchmark_interval
        return market_interval, benchmark_interval

    def _evaluate_strategy(
        self,
        *,
        current_price: float,
        completed_candles: list,
        bot_profit: float,
        now_ms: int,
    ) -> LifecycleEvaluation:
        protection = None
        bot = self.execution.active_bot
        feed = getattr(self.base_streaming, "swing_protection_feed", None)
        if (
            feed is not None
            and bot.name == "top_gainer_short"
            and bot.market_type == MarketType.FUTURES
            and bot.trailing
            and current_price > 0
            and bot.trailing_profit > 0.85
        ):
            protection = feed.resolve(
                candles=completed_candles,
                symbol=bot.pair,
                position=bot.position,
                reference_price=current_price,
                now_ms=now_ms,
                price_precision=self.execution.price_precision,
                not_before_ms=bot.deal.opening_timestamp + 1,
                max_distance_pct=min(2.5, bot.trailing_profit - 0.35),
            )
        context = LifecycleContext(
            bot=self.execution.active_bot,
            current_price=current_price,
            interval_ms=self.interval_ms,
            now_ms=now_ms,
            klines=self.klines or [],
            completed_candles=completed_candles,
            df=self.df,
            btc_df=self.btc_df,
            bb_metrics=self.bb_metrics,
            bot_profit=bot_profit,
            market_breadth=None,
            price_precision=self.execution.price_precision,
            swing_protection=protection,
        )
        return self.context_evaluator.evaluate(context)

    def _apply_strategy_signal(self, evaluation: LifecycleEvaluation) -> None:
        signal = evaluation.signal
        for message in signal.log_messages:
            self.execution.active_bot.add_log(message)

        update = signal.parameter_update
        if update is None:
            if signal.log_messages:
                self.execution.controller.save(self.execution.active_bot)
            return

        bot = self.execution.active_bot
        configuration_fields = {
            field
            for field in ("stop_loss", "trailing_profit", "trailing_deviation")
            if getattr(bot, field) != getattr(update, field)
        }
        parameters_changed = bool(configuration_fields)
        stop_price_changed = (
            update.trailing_stop_price is not None
            and update.trailing_stop_price != bot.deal.trailing_stop_loss_price
        )
        dynamic_trailing_changed = (
            update.enable_dynamic_trailing and not bot.dynamic_trailing
        )
        if (
            not parameters_changed
            and not dynamic_trailing_changed
            and not update.allow_stop_loss_widening
            and not stop_price_changed
        ):
            if signal.log_messages:
                self.execution.controller.save(bot)
            return

        bot.stop_loss = update.stop_loss
        bot.trailing_profit = update.trailing_profit
        bot.trailing_deviation = update.trailing_deviation
        if update.enable_dynamic_trailing:
            bot.dynamic_trailing = True
        if dynamic_trailing_changed:
            configuration_fields.add("dynamic_trailing")
        if (
            parameters_changed
            or dynamic_trailing_changed
            or update.allow_stop_loss_widening
        ):
            self.execution.active_bot = self.execution.update_parameters(
                allow_stop_loss_widening=update.allow_stop_loss_widening,
            )
        if stop_price_changed and update.trailing_stop_price is not None:
            self.execution.active_bot.deal.trailing_stop_loss_price = (
                update.trailing_stop_price
            )
            self.execution.place_trailing_stop_loss()
        self.execution.controller.save(
            self.execution.active_bot,
            configuration_fields=configuration_fields,
        )

    def _recovery_atr_pct(self, reference_price: float) -> float | None:
        if reference_price <= 0 or self.klines is None:
            return None

        closed_candles, _ = Candles.partition_closed_candles(
            self.klines,
            now_ms=int(time() * 1000),
        )
        atr = closed_candle_atr(closed_candles)
        if atr is None:
            return None

        return (atr / reference_price) * 100

    def compute_recovery_stop_loss_pct(
        self,
        reference_price: float,
        target_position: Position,
    ) -> float | None:
        if reference_price <= 0 or self.klines is None:
            self.execution.active_bot.add_log(
                "Recovery skipped: no valid reference price or kline structure."
            )
            return None

        closed_candles, _ = Candles.partition_closed_candles(
            self.klines,
            now_ms=int(time() * 1000),
        )
        if len(closed_candles) < self.RECOVERY_STRUCTURE_WINDOW:
            self.execution.active_bot.add_log(
                "Recovery skipped: fewer than four closed candles available for structure invalidation."
            )
            return None

        structure_candles = closed_candles[-self.RECOVERY_STRUCTURE_WINDOW :]
        if target_position == Position.short:
            structure_price = max(float(candle[2]) for candle in structure_candles)
            structure_distance_pct = (
                max(structure_price - reference_price, 0) / reference_price * 100
            )
        else:
            structure_price = min(float(candle[3]) for candle in structure_candles)
            structure_distance_pct = (
                max(reference_price - structure_price, 0) / reference_price * 100
            )

        atr_pct = self._recovery_atr_pct(reference_price)
        if atr_pct is None:
            buffered_structure_pct = (
                structure_distance_pct + self.RECOVERY_FALLBACK_BUFFER_PCT
            )
            recovery_stop_pct = max(
                self.execution.active_bot.stop_loss,
                buffered_structure_pct,
            )
            self.execution.active_bot.add_log(
                "Recovery ATR unavailable; using four-candle structure plus "
                f"{self.RECOVERY_FALLBACK_BUFFER_PCT:.2f}% fixed buffer."
            )
        else:
            buffered_structure_pct = (
                structure_distance_pct + self.RECOVERY_STRUCTURE_ATR_BUFFER * atr_pct
            )
            recovery_stop_pct = max(
                self.execution.active_bot.stop_loss,
                buffered_structure_pct,
                self.RECOVERY_ATR_FLOOR_MULTIPLIER * atr_pct,
            )

        if buffered_structure_pct > self.RECOVERY_STOP_CAP_PCT:
            self.execution.active_bot.add_log(
                "Recovery skipped: structure invalidation requires "
                f"{buffered_structure_pct:.2f}%, above "
                f"{self.RECOVERY_STOP_CAP_PCT:.2f}% cap."
            )
            return None

        recovery_stop_pct = min(recovery_stop_pct, self.RECOVERY_STOP_CAP_PCT)
        self.execution.active_bot.add_log(
            "Recovery hybrid stop computed at "
            f"{recovery_stop_pct:.2f}% "
            f"(structure distance {structure_distance_pct:.2f}%)."
        )
        return round_numbers(recovery_stop_pct, 2)

    def _start_recovery_cooldown(self) -> None:
        configured_symbol_cooldown = self.execution.symbol_info.cooldown
        bot_cooldown_seconds = self.execution.active_bot.cooldown * 60
        cooldown_seconds = max(
            configured_symbol_cooldown,
            bot_cooldown_seconds,
            self.RECOVERY_COOLDOWN_MINUTES * 60,
        )

        try:
            self.execution.symbols_crud.start_cooldown(
                symbol=self.execution.active_bot.pair,
                cooldown_seconds=cooldown_seconds,
            )
            self.execution.active_bot.add_log(
                f"Recovery cooldown started for {cooldown_seconds // 60} minutes."
            )
        except Exception as exc:
            self.execution.active_bot.add_log(
                f"Failed to start recovery symbol cooldown: {exc}"
            )

    def _source_loss_fiat(
        self,
        source_bot: BotModel,
        closing_price: float,
        contracts: float,
    ) -> float:
        entry_price = source_bot.deal.opening_price
        if entry_price <= 0 or closing_price <= 0 or contracts <= 0:
            return 0

        multiplier = (
            self.execution.kucoin_symbol_data.multiplier
            or self.execution.kucoin_futures_api.DEFAULT_MULTIPLIER
        )
        direction = 1 if source_bot.position == Position.long else -1
        price_pnl = (closing_price - entry_price) * contracts * multiplier * direction
        loss = max(-price_pnl, 0) + source_bot.deal.total_commissions
        return round_numbers(loss, 8)

    def _recovery_trailing_params(
        self,
        source_bot: BotModel,
        recovery_stop_pct: float,
    ) -> tuple[float, float]:
        trailing_profit = min(
            ceil(
                max(
                    source_bot.trailing_profit,
                    0.9 * recovery_stop_pct,
                )
                * 100
            )
            / 100,
            self.RECOVERY_TRAILING_PROFIT_CAP_PCT,
        )
        trailing_deviation = min(
            ceil(
                max(
                    source_bot.trailing_deviation,
                    0.45 * recovery_stop_pct,
                )
                * 100
            )
            / 100,
            trailing_profit - self.RECOVERY_TRAILING_MIN_GAP_PCT,
        )
        return (
            trailing_profit,
            max(
                round_numbers(trailing_deviation, 2),
                0,
            ),
        )

    def _prior_leg_was_loss(self) -> bool:
        """
        True when the most recent completed bot for this pair+name (within the
        active bot's cooldown window) closed at a loss. Used by the reversal
        circuit-breaker to avoid the loss → flip → loss → flip chain on
        chop-prone strategies.
        """
        try:
            cooldown_minutes = max(self.execution.active_bot.cooldown, 240)
            window_ms = cooldown_minutes * 60 * 1000
            now_ms = int(time() * 1000)
            candidates = self.execution.controller.get(
                status=Status.completed,
                bot_name=self.execution.active_bot.name,
                start_date=now_ms - window_ms,
                end_date=now_ms,
                limit=20,
            )
        except Exception as exc:
            self.execution.active_bot.add_log(
                f"Reversal circuit-breaker lookup failed ({exc}); allowing reversal."
            )
            return False

        for prev in candidates:
            if prev.pair != self.execution.active_bot.pair:
                continue
            if str(prev.id) == str(self.execution.active_bot.id):
                continue
            op = prev.deal.opening_price
            cp = prev.deal.closing_price
            if op <= 0 or cp <= 0:
                continue
            prev_direction = 1 if prev.position == Position.long else -1
            prev_pct = ((cp - op) / op) * 100 * prev_direction
            if prev_pct < 0:
                return True
        return False

    def recover_closed_position(self) -> BotModel:
        """Create one opposite pending bot only after the source stop filled."""
        source = self.execution.active_bot
        strategy = self.context_evaluator.resolve(source.name)
        stop_filled = any(
            order.deal_type == DealType.stop_loss and order.qty > 0 and order.price > 0
            for order in source.orders
        )
        eligible = (
            self.execution.recovery_source_enabled()
            and strategy.policy.recovery_enabled
            and stop_filled
            and not source.deal.recovery_cancelled
        )
        if not eligible:
            source.status = Status.completed
            self.execution.controller.save(source)
            return source
        target = Position.short if source.position == Position.long else Position.long
        if strategy.policy.block_reversal_after_loss and self._prior_leg_was_loss():
            source.add_log(
                "Recovery skipped: prior leg was a loss within the cooldown window."
            )
            source.status = Status.completed
            self._start_recovery_cooldown()
            self.execution.controller.save(source)
            return source
        stop_pct = self.compute_recovery_stop_loss_pct(
            source.deal.closing_price, target
        )
        if stop_pct is None:
            source.add_log(
                "Source stop filled; no recovery entry passed the structure/risk limits."
            )
            source.status = Status.completed
            self._start_recovery_cooldown()
            self.execution.controller.save(source)
            return source
        trailing_profit, trailing_deviation = self._recovery_trailing_params(
            source, stop_pct
        )
        closing_order = next(
            order
            for order in reversed(source.orders)
            if order.deal_type == DealType.stop_loss
            and order.qty > 0
            and order.price > 0
        )
        child = BotBase(
            pair=source.pair,
            fiat=source.fiat,
            quote_asset=source.quote_asset,
            fiat_order_size=AutotradeCrud().get_settings().base_order_size,
            futures_leverage=source.futures_leverage,
            candlestick_interval=source.candlestick_interval,
            market_type=source.market_type,
            close_condition=source.close_condition,
            cooldown=source.cooldown,
            dynamic_trailing=source.dynamic_trailing,
            dynamic_position_sizing=False,
            name=source.name,
            position=target,
            mode=source.mode,
            status=Status.pending,
            stop_loss=stop_pct,
            take_profit=source.take_profit,
            trailing=source.trailing,
            trailing_profit=trailing_profit,
            trailing_deviation=trailing_deviation,
            recovery_params=RecoveryParams(
                reversal_path="recovery",
                source_bot_id=source.id,
                source_close_order_id=str(closing_order.order_id),
                source_contracts=source.deal.closing_qty,
                source_loss_fiat=self._source_loss_fiat(
                    source, source.deal.closing_price, source.deal.closing_qty
                ),
                stop_loss_pct=stop_pct,
            ),
        )
        source.add_log(
            "Source stop fill confirmed; creating one linked pending recovery bot."
        )
        created = self.execution.controller.complete_with_recovery(source, child)
        self.execution.active_bot = BotModel.dump_from_table(created)
        return self.execution.active_bot

    def exit(self, close_price: float) -> BotModel:
        """
        Exit logic for futures positions.
        """
        if (
            self.execution.active_bot.deal.closing_qty > 0
            and self.execution.active_bot.deal.current_position_qty == 0
            and self.execution.active_bot.deal.closing_price == 0
        ):
            return self.execution.active_bot
        if (
            self.execution.active_bot.deal.closing_qty > 0
            and self.execution.active_bot.deal.closing_price > 0
            and self.execution.active_bot.deal.current_position_qty == 0
            and self.execution.active_bot.status != Status.completed
        ):
            return self.recover_closed_position()

        if self.execution.active_bot.status == Status.completed:
            if self.execution.active_bot.deal.position_size_order is not None:
                # A native stop can fill while an increase is still settling.
                # Cancel it and flatten any residual before retiring the bot.
                return self.execution.close_all(
                    deal_type=(
                        DealType.trailing_profit
                        if self.execution.active_bot.deal.trailing_stop_loss_price > 0
                        else DealType.stop_loss
                    )
                )
            return self.execution.active_bot

        if self.execution.awaiting_close_confirmation():
            return self.execution.active_bot

        current_price = round_numbers(close_price, self.execution.price_precision)
        self.execution.active_bot.deal.current_price = current_price
        self.execution.controller.save(self.execution.active_bot)

        if self.execution.active_bot.status == Status.pending:
            if self.execution.active_bot.entry_mode != EntryMode.immediate:
                return self.execution.active_bot
            if self.execution.active_bot.deal.opening_price == 0 and any(
                order.deal_type == DealType.base_order
                and order.status
                not in {OrderStatus.CANCELED, OrderStatus.EXPIRED, OrderStatus.REJECTED}
                for order in self.execution.active_bot.orders
            ):
                return self.execution.active_bot
            self.execution.active_bot.add_log(
                "Pending bot detected on exit tick; calling open_deal to place base_order and activate."
            )
            try:
                self.execution.active_bot = self.execution.open_deal()
            except EntryLiquidityError:
                return self.execution.active_bot
            return self.execution.active_bot

        direction = self.execution._direction_multiplier()

        # Anchor exit decisions to timestamp-confirmed completed candles
        # rather than list position.
        completed_candles: list = []
        now_ms = int(time() * 1000)
        if self.klines is not None:
            completed_candles, _ = Candles.partition_closed_candles(
                self.klines,
                now_ms=now_ms,
            )

        # Stop loss and trailing stop are KuCoin-native stop-limit orders.
        # The bot only acts when a closed candle settles beyond the limit
        # price: the stop-limit missed and the position needs a market close.
        intent = self.execution.active_bot.deal.conditional_close_order
        if (
            intent is not None
            and completed_candles
            and self.execution.stop_limit_missed(
                float(completed_candles[-1][4]), int(completed_candles[-1][6])
            )
        ):
            self.execution.controller.update_logs(
                f"Closed candle settled beyond the stop-limit price of the "
                f"{intent.deal_type.value} stop at {intent.stop_price}; "
                "closing the position at market.",
                self.execution.active_bot,
            )
            return self.execution.close_all(
                deal_type=intent.deal_type, market_only=True
            )

        position_name = getattr(
            self.execution.active_bot.position,
            "value",
            self.execution.active_bot.position,
        )

        # panic close low activity assets
        opening_price = self.execution.active_bot.deal.opening_price
        bot_profit = (
            ((current_price - opening_price) / opening_price) * 100 * direction
            if opening_price > 0
            else 0
        )
        evaluation = self._evaluate_strategy(
            current_price=current_price,
            completed_candles=completed_candles,
            bot_profit=bot_profit,
            now_ms=now_ms,
        )
        exit_intent = evaluation.signal.exit_intent
        if (
            evaluation.policy.strategy_exit_before_sizing
            and exit_intent is not None
            and exit_intent.kind == LifecycleExitKind.algorithmic_close
            and exit_intent.market_only
        ):
            self.execution.controller.update_logs(
                exit_intent.log_message,
                self.execution.active_bot,
            )
            return self.execution.close_all(algorithmic_close=True, market_only=True)

        if self.execution.active_bot.deal.position_size_order is not None:
            try:
                DynamicPositionSizing(self.execution).process(current_price)
            except RestError as exc:
                self.execution.controller.update_logs(
                    f"Pending sizing order lookup failed ({exc.response.message}); "
                    "continuing protective exits.",
                    self.execution.active_bot,
                )
            if self.execution.active_bot.status == Status.completed:
                return self.execution.active_bot

        self._apply_strategy_signal(evaluation)

        is_1_5_days = (
            self.execution.active_bot.deal.opening_timestamp
            and (now_ms - self.execution.active_bot.deal.opening_timestamp)
            >= 1.5 * 24 * 60 * 60 * 1000
        )
        # Panic close stale low-conviction positions after 1.5 days.
        if (
            evaluation.policy.stale_position_close_enabled
            and -1 <= bot_profit < 1
            and is_1_5_days
        ):
            self.execution.controller.update_logs(
                f"Panic close triggered for stale {position_name} position after 1.5 days with profit {bot_profit}. Closing position immediately.",
                self.execution.active_bot,
            )
            self.execution.close_all()
            return self.execution.active_bot

        recovery_params = (
            self.execution.active_bot.recovery_params
            if evaluation.policy.recovery_enabled
            else None
        )
        sl_pct = self.execution.active_bot.stop_loss
        is_recovery_bot = (
            evaluation.policy.recovery_enabled and self.execution._is_recovery_bot()
        )
        if (
            is_recovery_bot
            and recovery_params is not None
            and recovery_params.stop_loss_pct > 0
        ):
            sl_pct = recovery_params.stop_loss_pct
            if self.execution.active_bot.stop_loss != sl_pct:
                self.execution.active_bot.stop_loss = sl_pct
                self.execution.controller.save(
                    self.execution.active_bot, configuration_fields={"stop_loss"}
                )

        if self.execution.active_bot.deal.stop_loss_price == 0:
            entry_price = self.execution.active_bot.deal.opening_price
            low_price_stop_floor_pct = evaluation.policy.low_price_stop_floor_pct
            if (
                low_price_stop_floor_pct is not None
                and not is_recovery_bot
                and self.execution.active_bot.market_type == MarketType.FUTURES
                and 0 < entry_price < 0.05
                and sl_pct < low_price_stop_floor_pct
            ):
                self.execution.active_bot.add_log(
                    f"SL floored from {sl_pct:.2f}% to "
                    f"{low_price_stop_floor_pct:.2f}% for low-priced perpetual "
                    f"{self.execution.active_bot.pair} (entry {entry_price})."
                )
                sl_pct = low_price_stop_floor_pct
                self.execution.active_bot.stop_loss = sl_pct
                self.execution.controller.save(
                    self.execution.active_bot, configuration_fields={"stop_loss"}
                )
            delta = entry_price * (sl_pct / 100)
            self.execution.active_bot.deal.stop_loss_price = round_numbers(
                entry_price - (delta * direction),
                self.execution.price_precision,
            )

        # Trailing profit (price going down)
        if (
            self.execution.active_bot.trailing
            and self.execution.active_bot.deal.opening_price > 0
        ):
            if self.execution.active_bot.deal.trailing_stop_loss_price != 0:
                self.execution.reconcile_trailing_stop_loss()

            # First activation: derive the next trailing trigger from entry or the last trailing stop.
            if (
                self.execution.active_bot.dynamic_position_sizing
                and self.execution.active_bot.deal.trailing_profit_price > 0
            ):
                trailing_price = self.execution.active_bot.deal.trailing_profit_price
            elif self.execution.active_bot.deal.trailing_stop_loss_price == 0:
                trailing_price = self.execution.active_bot.deal.opening_price * (
                    1 + direction * (self.execution.active_bot.trailing_profit / 100)
                )
                trailing_price = round_numbers(
                    trailing_price, self.execution.price_precision
                )
            else:
                # Advance the trailing trigger in the profitable direction.
                trailing_price = (
                    self.execution.active_bot.deal.trailing_stop_loss_price
                    * (
                        1
                        + direction * (self.execution.active_bot.trailing_profit / 100)
                    )
                )
                trailing_price = round_numbers(
                    trailing_price, self.execution.price_precision
                )

            self.execution.active_bot.deal.trailing_profit_price = round_numbers(
                trailing_price, self.execution.price_precision
            )
            if (current_price - trailing_price) * direction >= 0:
                new_take_profit = current_price * (
                    1 + direction * ((self.execution.active_bot.trailing_profit) / 100)
                )
                update = evaluation.signal.parameter_update
                new_trailing_stop_loss = calculate_trailing_stop_price(
                    current_price=current_price,
                    opening_price=self.execution.active_bot.deal.opening_price,
                    trailing_deviation=self.execution.active_bot.trailing_deviation,
                    direction=direction,
                    price_precision=self.execution.price_precision,
                    floor_at_entry=(
                        update.trailing_stop_floor_at_entry
                        if update is not None
                        else False
                    ),
                )

                # Avoid duplicate logs
                old_trailing_profit_price = (
                    self.execution.active_bot.deal.trailing_profit_price
                )
                old_trailing_stop_loss = (
                    self.execution.active_bot.deal.trailing_stop_loss_price
                )

                # Keep the next trailing trigger ahead of the current price move.
                self.execution.active_bot.deal.trailing_profit_price = round_numbers(
                    new_take_profit, self.execution.price_precision
                )

                # Bot is not able to break ceiling profit
                # so time to close with net profit
                stop_is_profitable = (
                    new_trailing_stop_loss
                    - self.execution.active_bot.deal.opening_price
                ) * direction
                floor_at_entry = (
                    update.trailing_stop_floor_at_entry if update is not None else False
                )
                if (
                    stop_is_profitable > 0
                    or (floor_at_entry and stop_is_profitable == 0)
                ) and self.execution.should_refresh_trailing_stop_loss(
                    current_stop_price=self.execution.active_bot.deal.trailing_stop_loss_price,
                    new_stop_price=new_trailing_stop_loss,
                    direction=direction,
                    last_replace_ts_ms=self.execution.last_trailing_stop_replace_ts_ms(),
                ):
                    self.execution.active_bot.deal.trailing_stop_loss_price = (
                        new_trailing_stop_loss
                    )
                    self.execution.place_trailing_stop_loss()

                if (
                    old_trailing_stop_loss
                    != self.execution.active_bot.deal.trailing_stop_loss_price
                ):
                    self.execution.active_bot.add_log(
                        f"Updated trailing_stop_loss_price to {self.execution.active_bot.deal.trailing_stop_loss_price} and set trailing stop loss (stop loss in Kucoin)"
                    )

                if (
                    old_trailing_profit_price
                    != self.execution.active_bot.deal.trailing_profit_price
                ):
                    self.execution.active_bot.add_log(
                        f"Updated trailing_profit_price to {round_numbers(self.execution.active_bot.deal.trailing_profit_price, self.execution.price_precision)} and set trailing profit (profit in Kucoin)"
                    )

                self.execution.controller.save(self.execution.active_bot)
                if (
                    self.execution.active_bot.status == Status.completed
                    or self.execution.awaiting_close_confirmation()
                ):
                    return self.execution.active_bot
                if self.execution.active_bot.dynamic_position_sizing:
                    DynamicPositionSizing(self.execution).process(
                        current_price, trailing_profit_reached=True
                    )

        if (
            (
                not self.execution.active_bot.dynamic_position_sizing
                or not self.execution.active_bot.trailing
            )
            and self.execution.active_bot.take_profit > 0
            and self.execution.active_bot.deal.take_profit_price
            and self.execution.active_bot.deal.opening_price > 0
        ):
            if (
                current_price - self.execution.active_bot.deal.take_profit_price
            ) * direction >= 0:
                take_profit_result = self.execution.take_profit_order()
                return take_profit_result

        exit_intent = evaluation.signal.exit_intent
        if (
            exit_intent is not None
            and exit_intent.kind == LifecycleExitKind.algorithmic_close
        ):
            self.execution.controller.update_logs(
                exit_intent.log_message,
                self.execution.active_bot,
            )
            return self.execution.close_all(algorithmic_close=True)

        return self.execution.active_bot

    def process_tick(self) -> BotModel:
        bot = self.execution.active_bot
        if bot.status == Status.closed:
            return bot
        if (
            bot.status == Status.pending
            and bot.entry_mode == EntryMode.conditional_limit
            and not bot.orders
            and bot.deal.opening_qty == 0
        ):
            try:
                return self.execution.open_deal()
            except ConditionalEntryClosed as error:
                logging.info("Conditional entry %s: %s", bot.id, error)
                return self.execution.active_bot
            except (BinbotErrors, ValueError, RestError) as error:
                logging.warning("Conditional entry %s deferred: %s", bot.id, error)
                return self.execution.active_bot
        close_price = 0.0
        cls: Union[SpotPosition, FuturesPosition]
        if self.execution.active_bot.market_type == MarketType.FUTURES:
            cls = FuturesPosition(
                base_streaming=self.base_streaming,
                execution=self.execution,
            )
            cls.base_streaming.kucoin_benchmark_symbol = "XBTUSDTM"
            self.api = self.base_streaming.kucoin_futures_api
        else:
            cls = SpotPosition(
                base_streaming=self.base_streaming,
                execution=self.execution,
            )
            cls.base_streaming.kucoin_benchmark_symbol = "BTC-USDT"
            self.api = self.base_streaming.kucoin_api
            close_price = self.base_streaming.kucoin_api.get_ticker_price(
                self.execution.active_bot.pair
            )

        market_interval, benchmark_interval = self.lifecycle_candle_intervals()
        self.interval_ms = market_interval.get_ms()
        klines, btc_klines = cls.dataframe_ops(
            interval=market_interval,
            benchmark_interval=benchmark_interval,
        )
        # returns raw klines
        self.klines = klines
        self.btc_klines = btc_klines
        self.df = cls.df
        self.btc_df = cls.btc_df
        self.bb_metrics = cls.build_bb_metrics()
        if (
            isinstance(cls, FuturesPosition)
            and self.execution.active_bot.status == Status.active
        ):
            close_price = self.base_streaming.kucoin_futures_api.get_ticker_price(
                self.execution.active_bot.pair
            )
            cls.notify_stop_condition_hits(close_price)
        self.execution.active_bot = cls.order_updates()
        bot = self.execution.active_bot
        if bot.status in {Status.error, Status.inactive, Status.closed}:
            return bot
        if bot.status == Status.completed and bot.deal.position_size_order is None:
            return bot

        if bot.status != Status.completed:
            # Fetch position AFTER order_updates so any fill-promotion is already
            # reflected. Same single call as before; close_price stays last-price.
            position = None
            if bot.market_type == MarketType.FUTURES:
                position = self.base_streaming.kucoin_futures_api.get_futures_position(
                    bot.pair
                )
                if close_price <= 0:
                    close_price = (
                        self.base_streaming.kucoin_futures_api.get_ticker_price(
                            bot.pair
                        )
                    )

            if self.execution.awaiting_close_confirmation():
                return bot

            if not (bot.deal.closing_qty > 0 and bot.deal.current_position_qty == 0):
                self.execution.active_bot = cls.position_updates(position=position)

            if not close_price or close_price == 0:
                close_price = self.klines[-1][4]

            self.execution.active_bot.deal.current_price = close_price
            self.execution.controller.save(self.execution.active_bot)

        # A protective fill may complete the bot while an increase remains live.
        # exit() cancels that order and flattens any residual before retirement.
        try:
            self.execution.active_bot = self.exit(close_price)
            return self.execution.active_bot
        except RestError as kucoin_error:
            msg = kucoin_error.response.message
            self.execution.controller.update_logs(
                f"Error during deal exit orchestration. Message: {msg}",
                self.execution.active_bot,
            )
            return self.execution.active_bot
