from time import time
from uuid import uuid4

from pybinbot.models.deal import ConditionalCloseOrder
from typing import Type

from kucoin_universal_sdk.generate.futures.order import (
    GetStopOrderListItems,
    GetTradeHistoryItems,
    GetTradeHistoryReq,
)
from kucoin_universal_sdk.generate.futures.order.model_add_order_req import AddOrderReq
from kucoin_universal_sdk.model.common import RestError
from pybinbot import (
    BinanceKlineIntervals,
    BinbotErrors,
    BotModel,
    DealType,
    KucoinFutures,
    OrderBase,
    OrderModel,
    OrderStatus,
    OrderType,
    Position,
    Status,
    convert_to_kucoin_symbol,
    resolve_tick_size,
    stop_limit_price,
)

from api.databases.crud.bot_crud import BotTableCrud
from api.databases.crud.symbols_crud import SymbolsCrud
from api.databases.tables.bot_table import BotTable
from api.exchange_apis.kucoin.deals.base import KucoinBaseBalance
from api.exchange_apis.kucoin.futures.utils import (
    is_order_not_found,
)


class ProtectiveOrders(KucoinBaseBalance):
    """
    Shared state and plumbing for one KuCoin futures bot's native protection:
    exchange lookups, the persisted conditional-close identity, cancellation
    and fill backfill. StopLoss, TakeProfit and OrderExecution build on it.
    """

    STOP_LOSS_REPLACE_MIN_MOVE_RATIO = 0.0015  # 0.15% of price
    STOP_LOSS_REPLACE_MIN_TICKS = 2
    STOP_LOSS_REPLACE_COOLDOWN_MS = 30_000
    TERMINAL_STOP_ORDER_STATUSES = (
        OrderStatus.FILLED,
        OrderStatus.CANCELED,
        OrderStatus.EXPIRED,
        OrderStatus.REJECTED,
    )
    # How long to wait after the first (limit) close leg before checking its
    # fill status: KuCoin's order/position endpoints can lag fill processing.
    CLOSE_ALL_FILL_CHECK_SLEEP_S = 5.0

    def __init__(
        self,
        bot: BotModel,
        db_table: Type[BotTable] = BotTable,
        kucoin_futures_api: KucoinFutures | None = None,
        controller: BotTableCrud | None = None,
        symbols_crud: SymbolsCrud | None = None,
        interval_ms: int | None = None,
    ) -> None:
        super().__init__()
        self.active_bot = bot
        self.db_table = db_table
        self.kucoin_futures_api = kucoin_futures_api or KucoinFutures(
            key=self.config.kucoin_key,
            secret=self.config.kucoin_secret,
            passphrase=self.config.kucoin_passphrase,
        )
        if controller is not None:
            self.controller = controller
        else:
            self.controller = BotTableCrud()

        self.symbols_crud = symbols_crud or SymbolsCrud()
        self.interval_ms = (
            interval_ms or BinanceKlineIntervals(bot.candlestick_interval).get_ms()
        )
        self.symbol_info = self.symbols_crud.get_symbol(bot.pair)
        self.kucoin_futures_api.DEFAULT_LEVERAGE = self.active_bot.futures_leverage
        self.kucoin_symbol = convert_to_kucoin_symbol(bot)
        self.kucoin_symbol_data = self.kucoin_futures_api.get_symbol_info(
            self.kucoin_symbol
        )
        self.price_precision = self.symbol_info.price_precision
        # KuCoin's live contract tick is the price grid for every futures order;
        # the stored decimal count is only a fallback when it is missing.
        self.tick_size = resolve_tick_size(
            self.kucoin_symbol_data.tick_size, self.price_precision
        )

    def _direction_multiplier(self) -> int:
        return -1 if self.active_bot.position == Position.short else 1

    def matching_exchange_fill_timestamp(
        self,
        order: OrderModel,
        fallback_timestamp: int | None = None,
        *,
        last_fill: bool = False,
    ) -> int:
        """Return the first exchange fill time for an order, in milliseconds."""
        resolved_fallback = fallback_timestamp or order.timestamp
        try:
            fills = self.kucoin_futures_api.get_fills(order_id=str(order.order_id))
        except Exception as exc:
            self.active_bot.add_log(
                f"Unable to load fill timestamp for order {order.order_id}: {exc}. "
                "Using the exchange update timestamp."
            )
            return resolved_fallback

        matching_fills = [
            fill
            for fill in (fills.items or [])
            if str(fill.order_id) == str(order.order_id)
        ]
        trade_timestamps = [
            int(fill.trade_time) // 1_000_000
            for fill in matching_fills
            if fill.trade_time is not None
        ]
        if trade_timestamps:
            return max(trade_timestamps) if last_fill else min(trade_timestamps)

        created_timestamps = [
            int(fill.created_at)
            for fill in matching_fills
            if fill.created_at is not None
        ]
        if created_timestamps:
            return max(created_timestamps) if last_fill else min(created_timestamps)

        self.active_bot.add_log(
            f"No matching exchange fill timestamp found for order {order.order_id}. "
            "Using the exchange update timestamp."
        )
        return resolved_fallback

    def recovery_source_enabled(self) -> bool:
        params = self.active_bot.recovery_params
        return (
            params is not None
            and params.reversal_path == "source"
            and self.active_bot.name != "agent"
            and not self.active_bot.dynamic_position_sizing
        )

    def awaiting_close_confirmation(self) -> bool:
        """A complete native fill can precede the exchange position snapshot."""
        return self.active_bot.deal.closing_qty == 0 and any(
            order.deal_type
            in {DealType.stop_loss, DealType.trailing_profit, DealType.take_profit}
            and order.status == OrderStatus.FILLED
            and order.requested_qty > 0
            and order.qty >= order.requested_qty
            for order in self.active_bot.orders
        )

    def current_position_quantity(self) -> float:
        """Return live contracts, falling back to the latest known quantity.

        KuCoin occasionally omits or temporarily reports no position quantity
        immediately after a market fill. In that case current_position_qty is
        safer than the historical opening quantity after partial exits or ADL.
        """
        try:
            position = self.kucoin_futures_api.get_futures_position(self.kucoin_symbol)
        except Exception as exc:
            self.active_bot.add_log(
                f"Could not refresh current position quantity from KuCoin: {exc}. "
                "Using the last confirmed quantity."
            )
        else:
            raw_position_qty = position.current_qty
            if raw_position_qty is not None:
                # KuCoin reports whole contracts, already on the lot grid.
                live_qty = abs(float(raw_position_qty))
                self.active_bot.deal.current_position_qty = live_qty
                if live_qty > 0:
                    self.active_bot.deal.base_order_size = live_qty
                return live_qty

        if self.active_bot.deal.current_position_qty > 0:
            return self.active_bot.deal.current_position_qty
        return self.active_bot.deal.opening_qty

    def backfill_position_from_fills(self) -> BotModel:
        self.active_bot.add_log(
            "Position not found in exchange, cannot update size. ADL might have happened, or position might have been closed without bot's knowledge."
        )
        side = (
            GetTradeHistoryReq.SideEnum.BUY
            if self.active_bot.position == Position.short
            else GetTradeHistoryReq.SideEnum.SELL
        )

        start_at = self.active_bot.deal.opening_timestamp
        now_ms = int(time() * 1000)

        # Fetch both sides so fees can be replaced from authoritative history,
        # rather than added again every time a flat position is reconciled.
        history: dict[str, GetTradeHistoryItems] = {}
        page = 1
        while True:
            fills = self.kucoin_futures_api.get_fills(
                symbol=self.kucoin_symbol,
                start_at=start_at,
                end_at=now_ms,
                current_page=page,
                page_size=100,
            )
            for fill in fills.items or []:
                if (
                    not fill.trade_id
                    or not fill.order_id
                    or fill.side is None
                    or fill.symbol != self.kucoin_symbol
                    or float(fill.size or 0) <= 0
                    or float(fill.price or 0) <= 0
                ):
                    raise BinbotErrors("Cannot backfill an incomplete exchange fill")
                history[fill.trade_id] = fill
            if page >= (fills.total_page or 1):
                break
            page += 1
        closing_fills: dict[str, list[GetTradeHistoryItems]] = {}
        for fill in history.values():
            if fill.side is not None and fill.side.value == side.value:
                closing_fills.setdefault(str(fill.order_id), []).append(fill)
        self.active_bot.add_log(
            f"Fetched fills history to check for position updates. Number of fills found: {len(history)}."
        )
        if closing_fills:
            bot = self.active_bot
            intent = bot.deal.conditional_close_order
            if intent is not None and intent.order_id is None:
                # Submission can succeed even when its acknowledgement is lost.
                # Resolve ownership before an unmatched fill disables recovery.
                try:
                    details = self.kucoin_futures_api.retrieve_order_by_client_oid(
                        intent.client_oid
                    )
                    if (
                        not details.id
                        or details.client_oid != intent.client_oid
                        or details.symbol != self.kucoin_symbol
                    ):
                        raise BinbotErrors(
                            "Exchange lookup did not confirm the conditional close identity"
                        )
                except Exception as exc:
                    bot.add_log(
                        f"Deferring close backfill until conditional close "
                        f"{intent.client_oid} is resolved: {exc}"
                    )
                    return bot
                intent.order_id = str(details.id)
                self.controller.save(bot)
            for order_id, executions in closing_fills.items():
                quantity = sum(float(fill.size or 0) for fill in executions)
                price = (
                    sum(
                        float(fill.size or 0) * float(fill.price or 0)
                        for fill in executions
                    )
                    / quantity
                )
                executed_at = max(
                    int(fill.trade_time) // 1_000_000
                    if fill.trade_time is not None
                    else int(fill.created_at or 0)
                    for fill in executions
                )
                order = next(
                    (row for row in bot.orders if str(row.order_id) == order_id), None
                )
                if order is None:
                    owned_intent = (
                        intent
                        if intent is not None and intent.order_id == order_id
                        else None
                    )
                    first = executions[0]
                    order = OrderModel(
                        order_id=order_id,
                        client_oid=owned_intent.client_oid
                        if owned_intent is not None
                        else None,
                        requested_qty=owned_intent.requested_qty
                        if owned_intent is not None
                        else quantity,
                        stop_price=owned_intent.stop_price
                        if owned_intent is not None
                        else 0,
                        order_type=first.order_type.value
                        if first.order_type is not None
                        else "market",
                        time_in_force="GTC",
                        pair=self.kucoin_symbol,
                        timestamp=executed_at,
                        order_side=side.value,
                        qty=quantity,
                        price=price,
                        status=(
                            OrderStatus.PARTIALLY_FILLED
                            if owned_intent is not None
                            and quantity < owned_intent.requested_qty
                            else OrderStatus.FILLED
                        ),
                        deal_type=owned_intent.deal_type
                        if owned_intent is not None
                        else DealType.panic_close,
                    )
                    bot.orders.append(order)
                    if owned_intent is None:
                        # Price alone cannot prove a stop filled. An external
                        # manual close must never authorize an opposite trade.
                        bot.deal.recovery_cancelled = True
                if quantity < order.qty:
                    raise BinbotErrors("Exchange fill history is behind recorded fills")
                order.qty = quantity
                order.price = price
                if order.status not in self.TERMINAL_STOP_ORDER_STATUSES:
                    order.status = (
                        OrderStatus.FILLED
                        if order.requested_qty > 0 and quantity >= order.requested_qty
                        else OrderStatus.PARTIALLY_FILLED
                    )
                bot.deal.closing_timestamp = max(
                    bot.deal.closing_timestamp, executed_at
                )
            self.active_bot.deal.closing_qty = sum(
                float(fill.size or 0)
                for executions in closing_fills.values()
                for fill in executions
            )
            self.active_bot.deal.total_commissions = sum(
                float(fill.fee or 0) for fill in history.values()
            )
            self.active_bot.deal.current_position_qty = 0
            self.active_bot.add_log(
                f"Position size updated from fills history. New size: {self.active_bot.deal.closing_qty}."
            )
            self.finalize_close()
            return self.active_bot

        else:
            self.active_bot.add_log(
                "No fills found in history, cannot update position size. ADL might have happened, or position might have been closed without bot's knowledge."
            )
            self.active_bot.status = Status.error

        return self.active_bot

    def _is_take_profit_stop(self, order: GetStopOrderListItems) -> bool:
        """The exchange stop order triggers on the take profit side of the price.

        A long's stop loss triggers downward and its take profit upward; a short
        is the reverse. Orders that do not report a direction are never the
        take profit.
        """
        take_profit_direction = (
            GetStopOrderListItems.StopEnum.DOWN
            if self.active_bot.position == Position.short
            else GetStopOrderListItems.StopEnum.UP
        )
        return order.stop == take_profit_direction

    def _bot_known_stop_order(
        self,
        deal_type: DealType,
        fallback_price: float,
    ) -> tuple[float | None, int | None, str | None]:
        """
        Source of truth from the bot's local order list:
        return (price, timestamp_ms, order_id) of the most recent open stop
        order matching the requested deal type, or (None, None, None) if
        there is no matching local order.
        """
        for order in reversed(self.active_bot.orders):
            if order.deal_type != deal_type:
                continue
            if order.status in self.TERMINAL_STOP_ORDER_STATUSES:
                continue
            order_price = order.stop_price if order.stop_price > 0 else order.price
            ts = order.timestamp
            order_id = str(order.order_id) if order.order_id else None
            if order_price > 0:
                return order_price, ts, order_id
            if fallback_price > 0:
                return fallback_price, ts, order_id
            return None, ts, order_id
        return None, None, None

    def _exchange_stop_loss_details(
        self, order_id: str | None = None
    ) -> tuple[bool, float | None, float | None]:
        """
        Source of truth from the exchange.

        Returns ``(ok, price, qty)``:
          - ``ok=True, price=float``  → exchange has an SL at this price
          - ``ok=True, price=None``   → exchange confirmed no SL exists
            for the requested order id, or no stop exists when no id is passed
          - ``ok=False, price=None``  → query failed; caller must NOT treat
            this as "no SL", or it will cancel/replace a still-valid one.
        Quantity is ``None`` when KuCoin omits it.
        """
        try:
            stop_orders = self.kucoin_futures_api.get_all_stop_loss_orders(
                self.kucoin_symbol
            )
        except Exception as exc:
            self.active_bot.add_log(f"Could not query exchange stop orders: {exc}")
            return False, None, None

        if not stop_orders:
            return True, None, None

        # The take profit is a stop order too, on the opposite side of the
        # price. Without an id, only the stop loss side is wanted.
        matching_orders: list[GetStopOrderListItems] = [
            order for order in stop_orders if not self._is_take_profit_stop(order)
        ]
        if order_id is not None:
            matching_orders = [
                order for order in stop_orders if str(order.id or "") == order_id
            ]

        if not matching_orders:
            return True, None, None

        for order in matching_orders:
            stop_price = float(order.stop_price or 0)
            if stop_price > 0:
                raw_qty = order.size
                qty = abs(float(raw_qty)) if raw_qty is not None else None
                return True, stop_price, qty
        return True, None, None

    def place_conditional_close(
        self, stop_price: float, quantity: float, deal_type: DealType
    ) -> OrderModel | None:
        """Persist identity; resolve lost acknowledgements before conditional retry."""
        intent = self.active_bot.deal.conditional_close_order
        details = None
        if intent is not None:
            try:
                details = (
                    self.kucoin_futures_api.retrieve_order(intent.order_id)
                    if intent.order_id is not None
                    else self.kucoin_futures_api.retrieve_order_by_client_oid(
                        intent.client_oid
                    )
                )
            except RestError as exc:
                missing = is_order_not_found(exc)
                if not missing:
                    raise
                now_ms = int(time() * 1000)
                if intent.not_found_count == 0:
                    intent.not_found_since_ms = now_ms
                intent.not_found_count += 1
                self.controller.save(self.active_bot)
                if (
                    intent.order_id is not None
                    or intent.not_found_count < 3
                    or now_ms - intent.not_found_since_ms < 60_000
                ):
                    self.active_bot.add_log(
                        "Conditional acknowledgement unresolved; retaining the same clientOid and trigger."
                    )
                    return None
        else:
            intent = ConditionalCloseOrder(
                client_oid=str(uuid4()),
                requested_qty=quantity,
                stop_price=stop_price,
                deal_type=deal_type,
            )
            self.active_bot.deal.conditional_close_order = intent
            self.controller.save(self.active_bot)
        if details is not None:
            response = OrderBase(
                order_id=str(details.id),
                client_oid=intent.client_oid,
                requested_qty=intent.requested_qty,
                stop_price=intent.stop_price,
                pair=self.kucoin_symbol,
                order_type=OrderType.limit,
                time_in_force="GTC",
                order_side="buy"
                if self.active_bot.position == Position.short
                else "sell",
                price=float(details.avg_deal_price or 0),
                qty=float(details.filled_size or 0),
                timestamp=int(details.created_at or 0),
                status=OrderStatus.map_from_kucoin_status(details.status.value),
                deal_type=intent.deal_type,
            )
        else:
            intent.not_found_count = 0
            intent.not_found_since_ms = 0
            self.controller.save(self.active_bot)
            short = self.active_bot.position == Position.short
            response = self.kucoin_futures_api.place_futures_order(
                symbol=self.kucoin_symbol,
                side=AddOrderReq.SideEnum.BUY if short else AddOrderReq.SideEnum.SELL,
                order_type=OrderType.limit,
                price=stop_limit_price(
                    intent.stop_price,
                    self.active_bot.position,
                    self.tick_size,
                ),
                size=intent.requested_qty,
                leverage=self.active_bot.futures_leverage,
                stop=AddOrderReq.StopEnum.UP if short else AddOrderReq.StopEnum.DOWN,
                stop_price=intent.stop_price,
                stop_price_type=AddOrderReq.StopPriceTypeEnum.TRADE_PRICE,
                reduce_only=True,
                client_oid=intent.client_oid,
            )
        intent.order_id = str(response.order_id)
        response.deal_type = intent.deal_type
        response.client_oid = intent.client_oid
        response.requested_qty = intent.requested_qty
        response.stop_price = intent.stop_price
        if response.status == OrderStatus.FILLED and response.qty <= 0:
            response.status = OrderStatus.CANCELED
        order = OrderModel(**response.model_dump())
        existing = next(
            (
                row
                for row in self.active_bot.orders
                if str(row.order_id) == str(order.order_id)
            ),
            None,
        )
        if existing is None:
            self.active_bot.orders.append(order)
        else:
            existing.__dict__.update(order.__dict__)
            order = existing
        self.controller.save(self.active_bot)
        return order

    def cancel_current_sl(self, *, deal_type: DealType | None = None) -> None:
        """Cancel only this bot's protection, retaining execution history.

        Without ``deal_type`` it cancels the stop loss and trailing stop, and
        the persisted conditional-close identity that belongs to them. The
        native take profit has its own order and is cancelled only when asked
        for with ``deal_type=DealType.take_profit``.
        """
        owns_stop_intent = deal_type != DealType.take_profit
        cancellable = (
            {DealType.take_profit}
            if deal_type == DealType.take_profit
            else {DealType.stop_loss, DealType.trailing_profit}
        )
        # A replacement target can have been tightened in memory. Persist it
        # before cancelling protection so a delayed lookup cannot roll it back.
        self.controller.save(self.active_bot)
        intent = (
            self.active_bot.deal.conditional_close_order if owns_stop_intent else None
        )
        if intent is not None and intent.order_id is None:
            details = self.kucoin_futures_api.retrieve_order_by_client_oid(
                intent.client_oid
            )
            intent.order_id = str(details.id)
        owned: dict[str, OrderModel | None] = {
            str(order.order_id): order
            for order in self.active_bot.orders
            if order.deal_type in cancellable
            and (deal_type is None or order.deal_type == deal_type)
            and order.status not in self.TERMINAL_STOP_ORDER_STATUSES
        }
        if intent is not None and intent.order_id is not None:
            recorded = next(
                (
                    row
                    for row in self.active_bot.orders
                    if str(row.order_id) == intent.order_id
                ),
                None,
            )
            if (
                recorded is None
                or recorded.status not in self.TERMINAL_STOP_ORDER_STATUSES
            ):
                owned.setdefault(intent.order_id, recorded)
        if not owned:
            if owns_stop_intent:
                self.active_bot.deal.conditional_close_order = None
            return
        untriggered = {
            str(order.id)
            for order in self.kucoin_futures_api.get_all_stop_loss_orders(
                self.kucoin_symbol
            )
        }
        for order_id, local_order in owned.items():
            # Fills that order_updates already reconciled into the deal. A
            # triggered stop-limit can rest partially filled; those fills are
            # accounted for and must not block cancelling the remainder.
            recorded_filled_quantity = 0.0
            if local_order is not None and (
                local_order.requested_qty > 0
                or local_order.status == OrderStatus.PARTIALLY_FILLED
            ):
                # Older NEW rows used qty for the requested stop size.
                recorded_filled_quantity = local_order.qty
            known_filled_quantity = recorded_filled_quantity
            stop_cancellation = None
            standard_cancellation = None
            if order_id in untriggered:
                stop_cancellation = (
                    self.kucoin_futures_api.batch_cancel_stop_loss_orders([order_id])
                )
            else:
                details = self.kucoin_futures_api.retrieve_order(order_id)
                known_filled_quantity = max(
                    known_filled_quantity, float(details.filled_size or 0)
                )
                if details.is_active:
                    standard_cancellation = (
                        self.kucoin_futures_api.cancel_futures_order(order_id)
                    )
            try:
                details = self.kucoin_futures_api.retrieve_order(order_id)
            except RestError as exc:
                missing = is_order_not_found(exc)
                # Batch cancellation uses "200" per order; "200000" belongs
                # to the outer response envelope.
                acknowledged = (
                    stop_cancellation is not None
                    and any(
                        str(result.order_id) == order_id and str(result.code) == "200"
                        for result in stop_cancellation.data or []
                    )
                ) or (
                    standard_cancellation is not None
                    and order_id in (standard_cancellation.cancelled_order_ids or [])
                )
                if not missing or not acknowledged:
                    raise
                # The detail endpoint can temporarily lose an untriggered stop
                # after cancellation. An acknowledgement alone is insufficient:
                # verify removal and check history for a fill racing the cancel.
                if any(
                    str(order.id) == order_id
                    for order in self.kucoin_futures_api.get_all_stop_loss_orders(
                        self.kucoin_symbol
                    )
                ):
                    raise BinbotErrors(
                        "Conditional close cancellation is not confirmed; deferring replacement/exit"
                    ) from exc
                filled_quantity, _, _ = self.kucoin_futures_api.get_order_execution(
                    order_id
                )
            else:
                if details.is_active:
                    raise BinbotErrors(
                        "Conditional close cancellation is not confirmed; deferring replacement/exit"
                    )
                filled_quantity = float(details.filled_size or 0)
            if max(known_filled_quantity, filled_quantity) > recorded_filled_quantity:
                raise BinbotErrors(
                    "Conditional close filled during cancellation; reconcile its fills before another exit"
                )
            if local_order is not None:
                local_order.status = OrderStatus.CANCELED
                if recorded_filled_quantity == 0:
                    local_order.qty = 0
                    local_order.price = 0
        if owns_stop_intent:
            self.active_bot.deal.conditional_close_order = None
        self.controller.save(self.active_bot)

    def cleanup_native_protection_after_close(self) -> bool:
        """Confirm all owned protection is retired after the position closes."""

        cleanup_complete = True
        for deal_type in (None, DealType.take_profit):
            if deal_type == DealType.take_profit and any(
                order.deal_type == DealType.take_profit
                and order.status not in self.TERMINAL_STOP_ORDER_STATUSES
                and str(order.order_id) == f"pending:{order.client_oid}"
                for order in self.active_bot.orders
            ):
                self.active_bot.add_log(
                    "Take profit cleanup deferred until order_updates resolves its acknowledgement."
                )
                cleanup_complete = False
                continue
            try:
                self.cancel_current_sl(deal_type=deal_type)
            except Exception as exc:
                self.active_bot.add_log(
                    "Could not clean up exchange-native protection after the "
                    f"confirmed close ({exc})."
                )
                cleanup_complete = False
        return (
            cleanup_complete
            and self.active_bot.deal.conditional_close_order is None
            and all(
                order.status in self.TERMINAL_STOP_ORDER_STATUSES
                for order in self.active_bot.orders
                if order.deal_type
                in {DealType.stop_loss, DealType.trailing_profit, DealType.take_profit}
            )
        )

    def finalize_close(self) -> bool:
        """Finish exit accounting and protection cleanup before completing a bot.

        A flat bot remains active while acknowledgements, cancellation or fill
        prices are unresolved. Recovery sources remain active after cleanup so
        the lifecycle can commit the completed source and recovery together.
        """
        bot = self.active_bot
        if bot.deal.current_position_qty != 0 or bot.deal.closing_qty <= 0:
            return False
        cleanup_complete = self.cleanup_native_protection_after_close()
        closing_orders = [
            order
            for order in bot.orders
            if order.deal_type
            in {
                DealType.stop_loss,
                DealType.trailing_profit,
                DealType.take_profit,
                DealType.panic_close,
                DealType.algorithmic_close,
            }
            and order.qty > 0
        ]
        if not closing_orders or any(
            order.price <= 0 or order.status not in self.TERMINAL_STOP_ORDER_STATUSES
            for order in closing_orders
        ):
            return False
        bot.deal.closing_qty = sum(order.qty for order in closing_orders)
        bot.deal.closing_price = (
            sum(order.qty * order.price for order in closing_orders)
            / bot.deal.closing_qty
        )
        if not cleanup_complete:
            return False
        if not (
            self.recovery_source_enabled()
            and not bot.deal.recovery_cancelled
            and any(order.deal_type == DealType.stop_loss for order in closing_orders)
        ):
            bot.status = Status.completed
        return True
