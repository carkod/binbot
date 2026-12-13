import logging
from datetime import datetime
from html import escape
from math import isfinite
from kucoin_universal_sdk.generate.futures.order.model_add_order_req import AddOrderReq
from kucoin_universal_sdk.generate.futures.order.model_get_order_by_order_id_resp import (
    GetOrderByOrderIdResp,
)
from kucoin_universal_sdk.generate.futures.order.model_get_order_list_req import (
    GetOrderListReq,
    GetOrderListReqBuilder,
)
from kucoin_universal_sdk.generate.futures.order.model_get_order_list_items import (
    GetOrderListItems,
)
from kucoin_universal_sdk.generate.futures.order.model_get_stop_order_list_resp import (
    GetStopOrderListItems,
)
from kucoin_universal_sdk.model.common import RestError
from pybinbot import (
    ema,
    BotModel,
    Candles,
    DealType,
    EntryMode,
    ExchangeId,
    OrderModel,
    OrderStatus,
    OrderType,
    Position,
    Status,
    convert_to_kucoin_symbol,
    floor_price_to_tick,
    round_numbers,
)

from api.exchange_apis.kucoin.futures.entry_pricing import EntryPricing
from api.databases.tables.signals_table import SignalsTable
from api.databases.utils import get_db_session
from api.exchange_apis.kucoin.futures.utils import (
    is_order_not_found,
    anchor_stop_loss_to_planned_invalidation,
    normalize_entry_klines,
)
from api.exchange_apis.kucoin.futures.futures_deal import KucoinPositionDeal
from api.exchange_apis.kucoin.futures.liquidity import load_futures_order_book
from api.tools.constants import (
    TOP_GAINER_EARLY_MOMENTUM_ALGO,
    TOP_GAINER_SHORT_ALGO,
    TOP_GAINER_EARLY_MOMENTUM_PENDING_ENTRY_CANDLES,
    TOP_GAINER_FAILURE_REVERSAL_ALGO,
    TOP_GAINER_FAILURE_REVERSAL_PENDING_ENTRY_TTL_MS,
)
from streaming.base import BaseStreaming
from streaming.position_market import PositionMarket


class FuturesPosition(PositionMarket):
    PENDING_ENTRY_TTL_MS = 5 * 60 * 1000
    PENDING_TAKE_PROFIT_ACK_TIMEOUT_MS = 5 * 60 * 1000
    TOP_GAINER_ENTRY_REPRICE_COOLDOWN_MS = 30 * 1000
    TOP_GAINER_ENTRY_MAX_REPRICES = 2
    TOP_GAINER_ENTRY_REPRICE_MAX_UPLIFT_PCT = 1.0
    TOP_GAINER_ENTRY_MIN_MICRO_REGIME_STRENGTH = 0.52
    TOP_GAINER_ENTRY_MAX_UPPER_WICK_FRACTION = 0.30
    TERMINAL_ORDER_STATUSES = {
        OrderStatus.FILLED,
        OrderStatus.CANCELED,
        OrderStatus.EXPIRED,
        OrderStatus.REJECTED,
    }

    def __init__(
        self,
        base_streaming: BaseStreaming,
        execution: KucoinPositionDeal,
    ):
        super().__init__(
            execution=execution,
            base_streaming=base_streaming,
            api=base_streaming.kucoin_futures_api,
            symbol=execution.active_bot.pair,
        )
        self.base_streaming = base_streaming
        self.price_precision = execution.price_precision
        self.qty_precision = execution.symbol_info.qty_precision
        self.api = self.base_streaming.kucoin_futures_api

    def notify_stop_condition_hits(self, last_price: float) -> None:
        """Report armed stop conditions before reconciliation can retire the bot."""
        bot = self.execution.active_bot
        if (
            bot.status != Status.active
            or bot.deal.opening_price <= 0
            or not isfinite(last_price)
            or last_price <= 0
        ):
            return

        direction = 1 if bot.position == Position.long else -1
        dashboard_link = (
            f"{self.base_streaming.config.frontend_domain.rstrip('/')}"
            f"/bots/futures/edit/{bot.id}"
        )
        for order in bot.orders:
            if (
                order.deal_type not in {DealType.stop_loss, DealType.trailing_profit}
                or order.status in self.TERMINAL_ORDER_STATUSES
            ):
                continue
            trailing = order.deal_type == DealType.trailing_profit
            # Legacy order rows may predate the stored trigger-price field.
            threshold = order.stop_price
            if threshold <= 0:
                threshold = (
                    bot.deal.trailing_stop_loss_price
                    if trailing
                    else bot.deal.stop_loss_price
                )
            if threshold <= 0 or (last_price - threshold) * direction > 0:
                continue
            stop_type = "Trailing stop loss" if trailing else "Stop loss"
            self.base_streaming.telegram_delivery.send_once(
                f"<strong>{escape(bot.name)}</strong> #{escape(bot.pair)}\n"
                f"{stop_type} condition hit @ {threshold}\n"
                f'<a href="{escape(dashboard_link, quote=True)}">Dashboard</a>'
            )

    def is_pending_base_entry_expired(self, order: OrderModel, now_ms: int) -> bool:
        bot = self.execution.active_bot
        if bot.entry_mode == EntryMode.conditional_limit:
            return (
                bot.status == Status.pending
                and order.deal_type == DealType.base_order
                and bot.deal.opening_price == 0
                and now_ms >= bot.entry_expires_at
            )
        pending_entry_ttl_ms = self.PENDING_ENTRY_TTL_MS
        if self.execution.active_bot.name == TOP_GAINER_EARLY_MOMENTUM_ALGO:
            pending_entry_ttl_ms = (
                self.base_streaming.interval.get_ms()
                * TOP_GAINER_EARLY_MOMENTUM_PENDING_ENTRY_CANDLES
            )
        elif self.execution.active_bot.name == TOP_GAINER_FAILURE_REVERSAL_ALGO:
            pending_entry_ttl_ms = TOP_GAINER_FAILURE_REVERSAL_PENDING_ENTRY_TTL_MS
        pending_entry_started_at = self.execution.active_bot.deal.opening_timestamp
        if pending_entry_started_at == 0:
            pending_entry_started_at = order.timestamp

        return (
            self.execution.active_bot.status == Status.pending
            and order.deal_type == DealType.base_order
            and self.execution.active_bot.deal.opening_price == 0
            and now_ms - pending_entry_started_at > pending_entry_ttl_ms
        )

    def should_expire_order_by_age(self, order: OrderModel) -> bool:
        """
        Legacy interval-based expiry is still valid for transient non-position
        orders. Pending futures entries use the explicit 5-minute TTL path so
        they can be cancelled at the exchange before the bot is inactivated.
        Protective orders must remain owned until the exchange reports a
        terminal state.
        """
        return order.deal_type in {
            DealType.algorithmic_close,
            DealType.conversion,
            DealType.margin_short,
        }

    def confirm_close_from_position(self, filled_size: float) -> bool:
        kucoin_symbol = convert_to_kucoin_symbol(self.execution.active_bot)
        position = self.base_streaming.kucoin_futures_api.get_futures_position(
            kucoin_symbol
        )

        if position:
            current_qty = abs(float(position.current_qty))
            if current_qty > 0:
                self.execution.active_bot.deal.current_position_qty = current_qty
                return False
            self.execution.active_bot.deal.current_position_qty = 0

        elif filled_size > 0:
            self.execution.active_bot = self.execution.backfill_position_from_fills()
            self.execution.controller.save(data=self.execution.active_bot)
            return True

        return True

    def _retrieve_order_or_none(self, order_id: str) -> GetOrderByOrderIdResp | None:
        try:
            return self.base_streaming.kucoin_futures_api.retrieve_order(order_id)
        except RestError as error:
            if float(error.response.code) == 100001:
                return None
            raise error

    def _absolute_position_qty(self, kucoin_symbol: str) -> float:
        position = self.base_streaming.kucoin_futures_api.get_futures_position(
            kucoin_symbol
        )
        if position is None:
            return 0
        return abs(float(position.current_qty))

    def _apply_system_order_update(
        self,
        order: OrderModel,
        system_order: GetOrderByOrderIdResp,
        status: OrderStatus,
        filled_size: float,
        price_used: float,
    ) -> None:
        system_price = float(system_order.price or 0)
        if system_price > 0:
            order.price = round_numbers(system_price, self.price_precision)

        if status == OrderStatus.FILLED or filled_size > 0:
            order.qty = round_numbers(filled_size, self.qty_precision)
        order.status = status
        order.timestamp = system_order.created_at
        if price_used > 0:
            # A weighted average can have more precision than an individual tick.
            order.price = price_used
        elif filled_size > 0:
            order.price = 0

    def _activate_filled_base_order(
        self, order: OrderModel, log_message: str | None = None
    ) -> None:
        planned_stop_loss = self.execution.active_bot.stop_loss
        if self.execution.active_bot.deal.opening_price == 0:
            anchor_stop_loss_to_planned_invalidation(
                self.execution.active_bot, order.price
            )
        self.execution.active_bot.deal.opening_price = order.price
        self.execution.active_bot.deal.opening_qty = order.qty
        self.execution.active_bot.deal.current_position_qty = order.qty
        self.execution.active_bot.deal.base_order_size = order.qty
        self.execution.active_bot.deal.opening_timestamp = (
            self.execution.matching_exchange_fill_timestamp(order)
            if self.execution.active_bot.name == TOP_GAINER_SHORT_ALGO
            else order.timestamp
        )
        if log_message:
            self.execution.active_bot.add_log(log_message)
        self.execution.active_bot = self.execution.open_deal()
        # The runtime controller skips configuration fields unless named, and
        # open_deal() has just persisted the opening price. Saving stop_loss only
        # now means a crash in between cannot re-anchor it twice on restart.
        if self.execution.active_bot.stop_loss != planned_stop_loss:
            self.execution.controller.save(
                self.execution.active_bot, configuration_fields={"stop_loss"}
            )

    def _cancel_pending_entry_and_confirm_unfilled(
        self,
        order: OrderModel,
        kucoin_symbol: str,
        fill_log_message: str,
    ) -> bool:
        self.base_streaming.kucoin_futures_api.cancel_futures_order(str(order.order_id))

        refreshed_order = self._retrieve_order_or_none(str(order.order_id))
        if refreshed_order is None:
            logging.warning(
                "Pending entry %s remained unavailable after cancellation; "
                "keeping bot %s pending until cancellation and position state "
                "can be confirmed",
                order.order_id,
                self.execution.active_bot.id,
            )
            return False

        refreshed_status = OrderStatus.map_from_kucoin_status(
            refreshed_order.status.value
        )
        refreshed_filled_size = float(refreshed_order.filled_size)
        refreshed_price_used = float(refreshed_order.avg_deal_price)
        if refreshed_status == OrderStatus.FILLED and refreshed_filled_size <= 0:
            refreshed_status = OrderStatus.CANCELED

        actual_filled_size, actual_price_used = self.execution._actual_fill(order)
        if actual_filled_size > 0 and actual_price_used > 0:
            refreshed_filled_size = actual_filled_size
            refreshed_price_used = actual_price_used
            refreshed_status = OrderStatus.FILLED

        if refreshed_filled_size > 0 and refreshed_price_used > 0:
            self._apply_system_order_update(
                order,
                refreshed_order,
                refreshed_status,
                refreshed_filled_size,
                refreshed_price_used,
            )
            self.execution.controller.update_order(order)
            self._activate_filled_base_order(order, fill_log_message)
            self.execution.controller.save(data=self.execution.active_bot)
            return False

        if refreshed_filled_size > 0 or actual_filled_size > 0:
            self.execution.active_bot.add_log(
                f"Pending entry {order.order_id} has fills with an unresolved price; retaining bot."
            )
            self.execution.controller.save(self.execution.active_bot)
            return False

        position_qty = self._absolute_position_qty(kucoin_symbol)
        if position_qty > 0:
            logging.warning(
                "Pending entry %s reported no fill after cancellation, but %s "
                "still has %s contracts; keeping bot %s pending",
                order.order_id,
                kucoin_symbol,
                position_qty,
                self.execution.active_bot.id,
            )
            return False

        if refreshed_status not in {
            OrderStatus.CANCELED,
            OrderStatus.EXPIRED,
            OrderStatus.REJECTED,
        }:
            logging.warning(
                "Pending entry %s cancellation is not terminal (status=%s); "
                "keeping bot %s pending",
                order.order_id,
                refreshed_status.value,
                self.execution.active_bot.id,
            )
            return False

        self._apply_system_order_update(
            order,
            refreshed_order,
            refreshed_status,
            refreshed_filled_size,
            refreshed_price_used,
        )
        return True

    def _reprice_pending_top_gainer_entry(
        self,
        order: OrderModel,
        kucoin_symbol: str,
        now_ms: int,
    ) -> bool:
        bot = self.execution.active_bot
        if bot.entry_mode == EntryMode.conditional_limit:
            return False
        if (
            bot.name != TOP_GAINER_EARLY_MOMENTUM_ALGO
            or bot.status != Status.pending
            or bot.position != Position.long
            or bot.deal.opening_price != 0
            or order.deal_type != DealType.base_order
        ):
            return False

        base_orders = sorted(
            (
                candidate
                for candidate in bot.orders
                if candidate.deal_type == DealType.base_order
            ),
            key=lambda candidate: candidate.timestamp,
        )
        if not base_orders:
            return False

        initial_order = base_orders[0]
        reprice_count = len(base_orders) - 1
        if reprice_count >= self.TOP_GAINER_ENTRY_MAX_REPRICES:
            return False
        if now_ms - order.timestamp < self.TOP_GAINER_ENTRY_REPRICE_COOLDOWN_MS:
            return False

        reprice_is_valid, validation_reason = self._top_gainer_reprice_validation(
            now_ms
        )
        if not reprice_is_valid:
            logging.info(
                "Skipping pending top-gainer entry reprice for %s: %s",
                order.order_id,
                validation_reason,
            )
            return False

        try:
            order_book = load_futures_order_book(
                self.base_streaming.kucoin_futures_api,
                kucoin_symbol,
            )
        except Exception as exc:
            logging.warning(
                "Unable to reprice pending top-gainer entry %s from the live "
                "order book: %s",
                order.order_id,
                exc,
            )
            return False

        if order_book.data_age_ms > EntryPricing.ENTRY_BOOK_MAX_DATA_AGE_MS:
            logging.warning(
                "Skipping pending top-gainer entry reprice for %s because the "
                "order book is stale (age=%sms)",
                order.order_id,
                order_book.data_age_ms,
            )
            return False

        try:
            raw_tick_size = self.execution.kucoin_symbol_data.tick_size
            if raw_tick_size is None:
                raise ValueError("tick size is missing")
            tick_size = float(raw_tick_size)
            reprice_cap = floor_price_to_tick(
                initial_order.price
                * (1 + self.TOP_GAINER_ENTRY_REPRICE_MAX_UPLIFT_PCT / 100),
                tick_size,
            )
            best_bid = order_book.bids[0].price
            target_price = floor_price_to_tick(
                min(best_bid, reprice_cap),
                tick_size,
            )
        except (TypeError, ValueError) as exc:
            logging.warning(
                "Skipping pending top-gainer entry reprice for %s because "
                "tick-size data is invalid: %s",
                order.order_id,
                exc,
            )
            return False
        if target_price <= order.price:
            return False

        old_order_id = str(order.order_id)
        if not self._cancel_pending_entry_and_confirm_unfilled(
            order,
            kucoin_symbol,
            "Entry order filled while passive repricing cancellation was being "
            "processed. Bot activated with confirmed fill.",
        ):
            return True

        order.status = OrderStatus.CANCELED
        order.qty = 0
        self.execution.controller.update_order(order)

        try:
            available_balance = self.execution.compute_available_balance()
            required_margin = self.execution.required_margin_for_contracts(
                bot.deal.base_order_size,
                target_price,
            )
            if required_margin > available_balance:
                bot.status = Status.error
                bot.add_log(
                    "Pending top-gainer entry replacement stopped after "
                    f"cancelling order {old_order_id}: required futures margin "
                    f"{required_margin} {bot.fiat} exceeds available balance "
                    f"{available_balance} {bot.fiat}. Bot set to error."
                )
                self.execution.controller.save(data=bot)
                return True

            replacement = self.base_streaming.kucoin_futures_api.place_futures_order(
                symbol=kucoin_symbol,
                side=AddOrderReq.SideEnum.BUY,
                size=bot.deal.base_order_size,
                price=target_price,
                leverage=bot.futures_leverage,
                order_type=OrderType.limit,
                time_in_force=AddOrderReq.TimeInForceEnum.GOOD_TILL_CANCELED,
                post_only=True,
            )
        except Exception as exc:
            bot.status = Status.error
            bot.add_log(
                "Pending top-gainer entry replacement failed after cancelling "
                f"order {old_order_id}: {exc}. Bot set to error."
            )
            self.execution.controller.save(data=bot)
            logging.exception(
                "Failed to replace pending top-gainer entry %s for bot %s",
                old_order_id,
                bot.id,
            )
            return True

        replacement.deal_type = DealType.base_order
        replacement_order = OrderModel(**replacement.model_dump())
        bot.orders.append(replacement_order)
        bot.add_log(
            "Pending top-gainer entry repriced passively "
            f"({reprice_count + 1}/{self.TOP_GAINER_ENTRY_MAX_REPRICES}) from "
            f"{order.price} to {target_price} (best_bid={best_bid}, "
            f"cap={reprice_cap}); order {old_order_id} replaced by "
            f"{replacement_order.order_id}."
        )

        if replacement_order.status in self.TERMINAL_ORDER_STATUSES:
            if replacement_order.qty > 0 and replacement_order.price > 0:
                self._activate_filled_base_order(
                    replacement_order,
                    "Passively repriced entry filled during replacement "
                    "submission. Bot activated with confirmed fill.",
                )
                self.execution.controller.save(data=self.execution.active_bot)
                return True

            bot.status = Status.error
            bot.add_log(
                f"Replacement entry order {replacement_order.order_id} ended "
                f"with status {replacement_order.status.value} before fill. "
                "Bot set to error."
            )

        self.execution.controller.save(data=bot)
        return True

    def _top_gainer_reprice_validation(self, now_ms: int) -> tuple[bool, str]:
        bot = self.execution.active_bot
        if bot.signal_id is None:
            return False, "the originating signal is unavailable"

        try:
            with get_db_session() as session:
                signal = session.get(SignalsTable, bot.signal_id)
                if signal is None:
                    return False, f"signal {bot.signal_id} was not found"
                signal_context = signal.context
                signal_indicators = signal.indicators
        except Exception as exc:
            return False, f"signal validation is unavailable ({exc})"

        symbol_features = (signal_context.get("symbol_features") or {}).get(bot.pair)
        if not isinstance(symbol_features, dict):
            return False, "the signal has no symbol micro-regime context"

        micro_regime = symbol_features.get("micro_regime")
        micro_regime_strength = float(symbol_features.get("micro_regime_strength") or 0)
        micro_regime_transition = symbol_features.get("micro_regime_transition")
        if (
            micro_regime != "TREND_UP"
            or micro_regime_strength < self.TOP_GAINER_ENTRY_MIN_MICRO_REGIME_STRENGTH
        ):
            return (
                False,
                "signal micro-regime is not a strong TREND_UP "
                f"(regime={micro_regime}, strength={micro_regime_strength:.2f})",
            )
        if micro_regime_transition in {
            "BREAKDOWN",
            "ENTERED_TREND_DOWN",
            "VOLATILITY_EXPANSION",
        }:
            return (
                False,
                f"signal transition {micro_regime_transition} is not long-safe",
            )

        try:
            normalized_klines = normalize_entry_klines(self.klines)
            completed_candles, current_candle = Candles.partition_closed_candles(
                normalized_klines,
                now_ms=now_ms,
            )
            if current_candle is None or len(completed_candles) < 50:
                return False, "live candle history is incomplete"

            closes = [float(candle[4]) for candle in completed_candles[-50:]]
            current_open = float(current_candle[1])
            current_high = float(current_candle[2])
            current_low = float(current_candle[3])
            current_close = float(current_candle[4])
            closes.append(current_close)

            raw_reference_price = (
                signal_indicators.get("second_confirmation_close")
                or signal_indicators.get("current_price")
                or signal_indicators.get("close")
            )
            if raw_reference_price is None:
                return False, "the signal reference price is unavailable"
            reference_price = float(raw_reference_price)
        except TypeError, ValueError, ZeroDivisionError:
            return False, "live continuation inputs are invalid"

        ema20 = ema(closes, 20)[-1]
        ema50 = ema(closes, 50)[-1]
        if not current_close > ema20 > ema50:
            return (
                False,
                "live price structure no longer confirms TREND_UP "
                f"(close={current_close}, ema20={ema20}, ema50={ema50})",
            )
        if current_close < reference_price:
            return (
                False,
                f"continuation failed below signal reference {reference_price}",
            )

        live_extension_pct = (current_close / reference_price - 1) * 100
        if live_extension_pct > self.TOP_GAINER_ENTRY_REPRICE_MAX_UPLIFT_PCT:
            return (
                False,
                f"live extension {live_extension_pct:.2f}% exceeds the "
                f"{self.TOP_GAINER_ENTRY_REPRICE_MAX_UPLIFT_PCT:.2f}% cap",
            )
        if current_close < current_open:
            return False, "the live candle has reversed below its open"

        candle_range = current_high - current_low
        if candle_range <= 0:
            return False, "the live candle range is invalid"
        upper_wick_fraction = (
            current_high - max(current_open, current_close)
        ) / candle_range
        if upper_wick_fraction > self.TOP_GAINER_ENTRY_MAX_UPPER_WICK_FRACTION:
            return (
                False,
                f"live upper wick {upper_wick_fraction:.2f} indicates rejection",
            )

        return True, "live TREND_UP continuation remains valid"

    def _expire_unfilled_base_order(
        self, order: OrderModel, kucoin_symbol: str
    ) -> None:
        if not self._cancel_pending_entry_and_confirm_unfilled(
            order,
            kucoin_symbol,
            "Entry order filled while expiry cancellation was being processed. "
            "Bot activated with confirmed fill.",
        ):
            return

        if self.execution.active_bot.entry_mode == EntryMode.conditional_limit:
            self.execution.active_bot.add_log(
                f"Closed expired conditional bot after confirming entry {order.order_id} has no fills or position."
            )
            order.status = OrderStatus.EXPIRED
            order.qty = 0
            self.execution.active_bot.status = Status.closed
            self.execution.controller.save(self.execution.active_bot)
            return

        order.status = OrderStatus.EXPIRED
        order.qty = 0
        self.execution.controller.update_order(order)
        self.execution.active_bot.status = Status.error
        pending_entry_minutes = self.PENDING_ENTRY_TTL_MS // 60_000
        if self.execution.active_bot.name == TOP_GAINER_EARLY_MOMENTUM_ALGO:
            pending_entry_minutes = (
                self.base_streaming.interval.get_ms()
                * TOP_GAINER_EARLY_MOMENTUM_PENDING_ENTRY_CANDLES
                // 60_000
            )
        elif self.execution.active_bot.name == TOP_GAINER_FAILURE_REVERSAL_ALGO:
            pending_entry_minutes = (
                TOP_GAINER_FAILURE_REVERSAL_PENDING_ENTRY_TTL_MS // 60_000
            )
        self.execution.active_bot.add_log(
            f"Entry limit order {order.order_id} expired after {pending_entry_minutes} minutes without fill. "
            "Order cancelled, no position or fills remain, and bot set to error."
        )
        self.execution.controller.save(data=self.execution.active_bot)

    def record_protective_fill(
        self,
        order: OrderModel,
        filled_delta: float,
        execution_timestamp: int,
        fallback_timestamp: int,
    ) -> None:
        """Reconcile remaining exposure and closing accounting independently."""
        position = self.base_streaming.kucoin_futures_api.get_futures_position(
            convert_to_kucoin_symbol(self.execution.active_bot)
        )
        if position is not None:
            live_quantity = abs(float(position.current_qty))
            self.execution.active_bot.deal.current_position_qty = live_quantity
        else:
            # Absence alone can reflect endpoint lag. A closing
            # fill covering the tracked remainder confirms flat.
            tracked = self.execution.active_bot.deal.current_position_qty
            if order.qty >= order.requested_qty >= tracked and order.requested_qty > 0:
                # The order row may have committed before the deal update.
                # A full cumulative fill still confirms closure after restart,
                # even when the since-last-order-update delta is zero.
                live_quantity = 0
            else:
                live_quantity = max(0, tracked - max(0, filled_delta))
            self.execution.active_bot.deal.current_position_qty = live_quantity
        if live_quantity == 0:
            closing_orders = [
                row
                for row in self.execution.active_bot.orders
                if row.deal_type
                in {
                    DealType.stop_loss,
                    DealType.trailing_profit,
                    DealType.take_profit,
                    DealType.panic_close,
                }
                and row.qty > 0
            ]
            total_quantity = sum(row.qty for row in closing_orders)
            self.execution.active_bot.deal.current_position_qty = 0
            self.execution.active_bot.deal.closing_qty = total_quantity
            if all(
                row.price > 0 and row.status in self.TERMINAL_ORDER_STATUSES
                for row in closing_orders
            ):
                self.execution.active_bot.deal.closing_price = (
                    sum(row.qty * row.price for row in closing_orders) / total_quantity
                )
                self.execution.active_bot.deal.closing_timestamp = (
                    execution_timestamp
                    or self.execution.matching_exchange_fill_timestamp(
                        order,
                        fallback_timestamp=fallback_timestamp,
                        last_fill=True,
                    )
                )
                if not (
                    order.deal_type == DealType.stop_loss
                    and self.execution.active_bot.recovery_params is not None
                    and self.execution.recovery_source_enabled()
                ):
                    self.execution.active_bot.status = Status.completed
                # A native fill ends the position; a stop-loss fill leaves the
                # take profit resting and a take-profit fill leaves the stop.
                self.execution.cleanup_native_protection_after_close()

    def order_updates(self) -> BotModel:
        """
        Take order id from list of bot.orders
        and fetch order details from exchange
        """
        # Resolve identities before any stop fill can complete the bot and run
        # cleanup. This pass only reads exchange state; it never submits orders.
        resolved: dict[str, GetOrderByOrderIdResp] = {}
        bot = self.execution.active_bot
        was_completed = bot.status == Status.completed
        for order in bot.orders:
            if not (
                order.deal_type == DealType.take_profit
                and order.status not in self.TERMINAL_ORDER_STATUSES
                and order.client_oid is not None
                and str(order.order_id) == f"pending:{order.client_oid}"
            ):
                continue
            try:
                details = (
                    self.base_streaming.kucoin_futures_api.retrieve_order_by_client_oid(
                        order.client_oid
                    )
                )
            except Exception as error:
                if (
                    isinstance(error, RestError)
                    and is_order_not_found(error)
                    and (
                        int(datetime.now().timestamp() * 1000) - order.timestamp
                        >= self.PENDING_TAKE_PROFIT_ACK_TIMEOUT_MS
                    )
                ):
                    try:
                        resting: GetStopOrderListItems | GetOrderListItems | None = (
                            next(
                                (
                                    row
                                    for row in self.base_streaming.kucoin_futures_api.get_all_stop_loss_orders(
                                        convert_to_kucoin_symbol(bot)
                                    )
                                    if row.client_oid == order.client_oid
                                ),
                                None,
                            )
                        )
                        # A triggered TP leaves the stop list. Check active
                        # limits and finished orders before declaring absence,
                        # so an intervening partial fill remains owned.
                        if resting is None:
                            for status in (
                                GetOrderListReq.StatusEnum.ACTIVE,
                                GetOrderListReq.StatusEnum.DONE,
                            ):
                                page = 1
                                while True:
                                    request = (
                                        GetOrderListReqBuilder()
                                        .set_symbol(convert_to_kucoin_symbol(bot))
                                        .set_status(status)
                                        .set_start_at(order.timestamp)
                                        .set_current_page(page)
                                        .build()
                                    )
                                    history = self.base_streaming.kucoin_futures_api.futures_order_api.get_order_list(
                                        request
                                    )
                                    resting = next(
                                        (
                                            row
                                            for row in history.items or []
                                            if row.client_oid == order.client_oid
                                        ),
                                        None,
                                    )
                                    if resting is not None or page >= (
                                        history.total_page or 1
                                    ):
                                        break
                                    page += 1
                                if resting is not None:
                                    break
                        if resting is not None:
                            # List and detail models use distinct enum classes;
                            # normalize to wire values before changing models.
                            details = GetOrderByOrderIdResp.model_validate(
                                resting.model_dump(mode="json")
                            )
                    except Exception as lookup_error:
                        bot.add_log(
                            f"Take profit acknowledgement still unresolved: {lookup_error}"
                        )
                        self.execution.controller.save(bot)
                        continue
                    if resting is None:
                        order.status = OrderStatus.EXPIRED
                        bot.add_log(
                            "Take profit submission expired after five minutes: client ID not found in native stops, active limits or finished orders."
                        )
                        self.execution.controller.save(bot)
                        continue
                else:
                    bot.add_log(f"Take profit acknowledgement pending: {error}")
                    self.execution.controller.save(bot)
                    continue
            if not details.id:
                bot.add_log(
                    "Take profit lookup has no exchange order ID yet; retaining the pending identity."
                )
                self.execution.controller.save(bot)
                continue
            order.order_id = str(details.id)
            resolved[str(order.order_id)] = details
            self.execution.controller.save(bot)

        for order in list(bot.orders):
            if (
                order.deal_type == DealType.take_profit
                and str(order.order_id) == f"pending:{order.client_oid}"
            ):
                continue
            pending_details = resolved.get(str(order.order_id))
            needs_close_confirmation = (
                order.status == OrderStatus.FILLED
                and order.qty > 0
                and order.deal_type
                in {
                    DealType.stop_loss,
                    DealType.trailing_profit,
                    DealType.take_profit,
                    DealType.panic_close,
                }
                and self.execution.active_bot.deal.closing_qty == 0
            )
            if order.status in self.TERMINAL_ORDER_STATUSES and not (
                (order.qty > 0 and order.price <= 0) or needs_close_confirmation
            ):
                continue

            if self.base_streaming.exchange == ExchangeId.KUCOIN:
                kucoin_symbol = convert_to_kucoin_symbol(self.execution.active_bot)

                # Check if order is expired based on 15m interval
                # this should be a good measure, because candles have closed
                interval_ms = self.base_streaming.interval.get_ms()
                now_ms = int(datetime.now().timestamp() * 1000)
                order_ms = int(order.timestamp)
                is_expired = (now_ms - order_ms) > interval_ms
                is_pending_entry_expired = self.is_pending_base_entry_expired(
                    order, now_ms
                )

                try:
                    # Fetch order details as source of truth for status/fills
                    system_order = pending_details or (
                        self.base_streaming.kucoin_futures_api.retrieve_order(
                            str(order.order_id)
                        )
                    )
                    if is_expired and self.should_expire_order_by_age(order):
                        self.execution.bot_crud.delete_order(
                            order_id=str(order.order_id),
                            bot_id=str(self.execution.active_bot.id),
                        )
                        raise RestError(
                            msg=f"Order {order.order_id} is expired based on time threshold. Marking as expired.",
                            response=type(
                                "obj",
                                (object,),
                                {"code": 100001, "message": "Order expired"},
                            )(),
                        )
                    status = OrderStatus.map_from_kucoin_status(
                        system_order.status.value
                    )
                    filled_size = float(system_order.filled_size or 0)
                    price_used = float(system_order.avg_deal_price or 0)
                    execution_timestamp = 0
                    protective = order.deal_type in {
                        DealType.take_profit,
                        DealType.stop_loss,
                        DealType.panic_close,
                        DealType.trailing_profit,
                    }
                    if protective and (filled_size > 0 or status == OrderStatus.FILLED):
                        if filled_size <= 0 or price_used <= 0:
                            confirmed_qty, confirmed_price, execution_timestamp = (
                                self.base_streaming.kucoin_futures_api.get_order_execution(
                                    str(order.order_id)
                                )
                            )
                            filled_size = max(filled_size, confirmed_qty)
                            if confirmed_price > 0:
                                price_used = confirmed_price
                        if (
                            status == OrderStatus.FILLED
                            and filled_size <= 0
                            and not system_order.cancel_exist
                        ):
                            status = OrderStatus.NEW
                    if protective and filled_size < order.qty:
                        # Cumulative fills cannot shrink. An older exchange
                        # snapshot must not make a later fill count twice.
                        continue
                    if protective and filled_size == order.qty and price_used <= 0:
                        price_used = order.price
                    if (
                        order.deal_type != DealType.base_order
                        and status == OrderStatus.FILLED
                        and filled_size <= 0
                    ):
                        status = OrderStatus.CANCELED

                    if (
                        order.deal_type == DealType.base_order
                        and self.execution.active_bot.deal.opening_price == 0
                        and status == OrderStatus.FILLED
                        and filled_size <= 0
                    ):
                        status = OrderStatus.CANCELED

                    if (
                        order.deal_type == DealType.base_order
                        and self.execution.active_bot.deal.opening_price == 0
                        and filled_size <= 0
                        and status
                        in {
                            OrderStatus.CANCELED,
                            OrderStatus.EXPIRED,
                            OrderStatus.REJECTED,
                        }
                    ):
                        actual_filled_size, actual_price_used = (
                            self.execution._actual_fill(order)
                        )
                        if actual_filled_size > 0 and actual_price_used > 0:
                            filled_size = actual_filled_size
                            price_used = actual_price_used
                            status = OrderStatus.FILLED
                        elif actual_filled_size > 0:
                            self.execution.active_bot.add_log(
                                f"Entry order {order.order_id} has fills with an unresolved price; retaining bot."
                            )
                            self.execution.controller.save(self.execution.active_bot)
                            continue
                        else:
                            position_qty = self._absolute_position_qty(kucoin_symbol)
                            if position_qty > 0:
                                logging.warning(
                                    "Entry order %s reported terminal status %s "
                                    "without fills, but %s still has %s contracts; "
                                    "keeping bot %s pending for reconciliation",
                                    order.order_id,
                                    status.value,
                                    kucoin_symbol,
                                    position_qty,
                                    self.execution.active_bot.id,
                                )
                                continue

                    previous_qty = order.qty
                    previous_order = order.model_dump()

                    if (
                        order.deal_type == DealType.base_order
                        and self.execution.active_bot.deal.opening_price == 0
                        and 0 < filled_size < previous_qty
                        and status not in self.TERMINAL_ORDER_STATUSES
                    ):
                        self._cancel_pending_entry_and_confirm_unfilled(
                            order,
                            kucoin_symbol,
                            "Entry order partially filled and its remainder was "
                            "cancelled. Bot activated with the final confirmed fill.",
                        )
                        continue

                    self._apply_system_order_update(
                        order, system_order, status, filled_size, price_used
                    )

                    if (
                        order.deal_type == DealType.base_order
                        and self.execution.active_bot.deal.opening_price == 0
                        and filled_size > 0
                    ):
                        if status != OrderStatus.FILLED:
                            self.base_streaming.kucoin_futures_api.cancel_futures_order(
                                str(order.order_id)
                            )
                            order.status = OrderStatus.CANCELED
                        self.execution.controller.update_order(order)
                        self.execution.active_bot.add_log(
                            f"Order {order.order_id} updated from system"
                        )
                        self._activate_filled_base_order(order)
                        self.execution.controller.save(data=self.execution.active_bot)
                        continue

                    if (
                        order.deal_type == DealType.base_order
                        and self.execution.active_bot.deal.opening_price == 0
                        and status
                        in {
                            OrderStatus.CANCELED,
                            OrderStatus.EXPIRED,
                            OrderStatus.REJECTED,
                        }
                    ):
                        if (
                            self.execution.active_bot.entry_mode
                            == EntryMode.conditional_limit
                            and (
                                is_pending_entry_expired
                                or status == OrderStatus.EXPIRED
                            )
                        ):
                            # Fill history and the exchange position were checked above.
                            self.execution.active_bot.add_log(
                                f"Closed expired conditional bot: entry {order.order_id} has no fills or position."
                            )
                            self.execution.active_bot.status = Status.closed
                            self.execution.controller.save(self.execution.active_bot)
                            return self.execution.active_bot
                        self.execution.controller.update_order(order)
                        self.execution.active_bot.status = Status.error
                        self.execution.active_bot.add_log(
                            f"Entry limit order {order.order_id} ended with status {status.value} before fill. "
                            "Bot set to error."
                        )
                        self.execution.controller.save(data=self.execution.active_bot)
                        continue

                    if is_pending_entry_expired:
                        self._expire_unfilled_base_order(order, kucoin_symbol)
                        if self.execution.active_bot.status == Status.closed:
                            return self.execution.active_bot
                        continue

                    if self._reprice_pending_top_gainer_entry(
                        order,
                        kucoin_symbol,
                        now_ms,
                    ):
                        continue

                    execution_changed = any(
                        previous_order[field] != getattr(order, field)
                        for field in ("qty", "price", "status")
                    )
                    if not execution_changed and not (protective and filled_size > 0):
                        continue
                    if execution_changed:
                        self.execution.controller.update_order(order)
                        self.execution.active_bot.add_log(
                            f"Order {order.order_id} reconciled from exchange"
                        )

                    if protective and filled_size > 0:
                        self.record_protective_fill(
                            order,
                            max(0, filled_size - previous_qty),
                            execution_timestamp,
                            int(
                                system_order.end_at or system_order.updated_at or now_ms
                            ),
                        )

                    self.execution.controller.save(data=self.execution.active_bot)

                except RestError as e:
                    if float(e.response.code) == 100001:
                        try:
                            if order.deal_type == DealType.base_order:
                                filled_size, price_used = self.execution._actual_fill(
                                    order
                                )
                                position_qty = self._absolute_position_qty(
                                    kucoin_symbol
                                )
                                if filled_size > 0 and price_used > 0:
                                    order.qty = round_numbers(
                                        filled_size, self.qty_precision
                                    )
                                    order.price = round_numbers(
                                        price_used, self.price_precision
                                    )
                                    order.status = OrderStatus.FILLED
                                    self.execution.controller.update_order(order)
                                    self._activate_filled_base_order(
                                        order,
                                        "Entry order was temporarily unavailable, "
                                        "but its fill was confirmed from exchange fills. "
                                        "Bot activated with confirmed fill.",
                                    )
                                    self.execution.controller.save(
                                        data=self.execution.active_bot
                                    )
                                else:
                                    logging.warning(
                                        "Pending entry %s returned 100001; exact "
                                        "fills=%s and position_qty=%s. Keeping bot "
                                        "%s pending for reconciliation",
                                        order.order_id,
                                        filled_size,
                                        position_qty,
                                        self.execution.active_bot.id,
                                    )
                            elif order.deal_type in {
                                DealType.stop_loss,
                                DealType.trailing_profit,
                                DealType.take_profit,
                                DealType.panic_close,
                            }:
                                quantity, price, executed_at = (
                                    self.base_streaming.kucoin_futures_api.get_order_execution(
                                        str(order.order_id)
                                    )
                                )
                                if quantity > 0 and quantity >= order.qty:
                                    previous_quantity = order.qty
                                    order.qty = quantity
                                    if price > 0:
                                        order.price = price
                                    elif quantity > previous_quantity:
                                        order.price = 0
                                    if (
                                        order.requested_qty > 0
                                        and quantity >= order.requested_qty
                                    ):
                                        order.status = OrderStatus.FILLED
                                    self.execution.controller.update_order(order)
                                    self.record_protective_fill(
                                        order,
                                        max(0, quantity - previous_quantity),
                                        executed_at,
                                        now_ms,
                                    )
                                self.execution.active_bot.add_log(
                                    "Protective order details unavailable; retaining identity and reconciling exact fill history."
                                )
                                self.execution.controller.save(
                                    data=self.execution.active_bot
                                )
                            elif self.should_expire_order_by_age(order):
                                self.execution.cancel_current_sl()
                                self.execution.active_bot.add_log(
                                    f"Order {order.order_id} expired and cancelled.",
                                )
                                self.execution.controller.save(
                                    data=self.execution.active_bot
                                )
                            else:
                                self.execution.bot_crud.delete_order(
                                    order_id=str(order.order_id),
                                    bot_id=str(self.execution.active_bot.id),
                                )
                                self.execution.active_bot.orders = [
                                    active_order
                                    for active_order in self.execution.active_bot.orders
                                    if str(active_order.order_id) != str(order.order_id)
                                ]
                                self.execution.active_bot.add_log(
                                    f"Protective order {order.order_id} was not found on exchange. Removed stale local record.",
                                )
                                self.execution.controller.save(
                                    data=self.execution.active_bot
                                )
                        except Exception as cancel_e:
                            self.execution.active_bot.add_log(
                                f"Failed to reconcile exchange order {order.order_id} "
                                f"for {kucoin_symbol}: {str(cancel_e)}"
                            )
                            self.execution.controller.save(
                                data=self.execution.active_bot
                            )
                    else:
                        raise e

        # A completed position may still own native protection after a lost
        # acknowledgement. Its non-terminal rows keep it selected for cleanup.
        if was_completed:
            self.execution.cleanup_native_protection_after_close()
            self.execution.controller.save(self.execution.active_bot)
        return self.execution.active_bot
