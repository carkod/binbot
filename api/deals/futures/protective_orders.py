import logging
from decimal import ROUND_DOWN, Decimal
from time import time
from typing import Type
from uuid import uuid4

from pybinbot import (
    BinanceKlineIntervals,
    BinbotErrors,
    BotModel,
    DealType,
    ExchangeOrder,
    Fill,
    ExchangeId,
    FuturesExchange,
    OrderBase,
    OrderModel,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    ProtectiveOrder,
    Status,
    StopDirection,
    TriggerPriceType,
    resolve_tick_size,
    tick_size_at_price,
    stop_limit_price,
)
from pybinbot.models.deal import ConditionalCloseOrder

from api.databases.crud.autotrade_crud import AutotradeCrud, PaperAutotradeCrud
from api.databases.crud.bot_crud import BotTableCrud
from api.databases.crud.paper_bot_crud import PaperBotCrud
from api.databases.crud.symbols_crud import SymbolsCrud
from api.databases.tables.bot_table import BotTable
from api.exchange_apis.futures_exchange import futures_exchange, same_client_oid
from api.exchange_apis.kucoin.deals.base import KucoinBaseBalance


def finished_status(order: ExchangeOrder) -> OrderStatus:
    """A finished order reads as FILLED, the way KuCoin reports "done".

    Binbot's rules then tell a fill from a cancel by the filled size and by
    whether a cancel was requested, so a finished order whose fill the
    exchange has not reported yet is not mistaken for a cancel.
    """
    if order.status == OrderStatus.CANCELED:
        return OrderStatus.FILLED
    return order.status


class ProtectiveOrders(KucoinBaseBalance):
    """
    Shared state and plumbing for one futures bot's native protection:
    exchange lookups, the persisted conditional-close identity, cancellation
    and fill backfill. StopLoss, TakeProfit and OrderExecution build on it.
    """

    # Where this deal's bots and settings are stored. SimulatedPositionDeal
    # points both at the paper tables.
    crud_class: type[BotTableCrud] | type[PaperBotCrud] = BotTableCrud
    settings_crud: type[AutotradeCrud] | type[PaperAutotradeCrud] = AutotradeCrud
    controller: BotTableCrud | PaperBotCrud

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
    # A position can read flat before the fill history lists the close.
    MISSING_CLOSE_FILL_ATTEMPTS = 3
    MISSING_CLOSE_FILL_WINDOW_MS = 60_000
    # Bot id to (first miss in ms, misses). Shared by all instances in the
    # process; a restart only restarts the wait.
    missing_close_fills: dict[str, tuple[int, int]] = {}

    def __init__(
        self,
        bot: BotModel,
        db_table: Type[BotTable] = BotTable,
        futures_api: FuturesExchange | None = None,
        controller: BotTableCrud | PaperBotCrud | None = None,
        symbols_crud: SymbolsCrud | None = None,
        interval_ms: int | None = None,
    ) -> None:
        super().__init__()
        self.active_bot = bot
        self.db_table = db_table
        self.futures_api = futures_api or futures_exchange(
            ExchangeId(self.autotrade_settings.exchange_id), self.config
        )
        self.controller = controller or self.crud_class()

        self.symbols_crud = symbols_crud or SymbolsCrud()
        self.interval_ms = (
            interval_ms or BinanceKlineIntervals(bot.candlestick_interval).get_ms()
        )
        self.symbol_info = self.symbols_crud.get_symbol(bot.pair)
        # The contract's name on the configured exchange (symbol_exchange).
        self.exchange_symbol = self.symbol_info.symbol
        self.contract_spec = self.futures_api.get_contract_spec(self.exchange_symbol)
        self.price_precision = self.symbol_info.price_precision
        # KuCoin's live contract tick is the price grid for every futures order;
        # the stored decimal count is only a fallback when it is missing.
        self.tick_size = resolve_tick_size(
            self.contract_spec.tick_size, self.price_precision
        )

    def to_lot_grid(
        self, quantity: Decimal | float, rounding: str = ROUND_DOWN
    ) -> float:
        """``quantity`` in whole lots of the contract, rounded down by
        default. Whole contracts come back as an int, so KuCoin sizes read
        as before; Hyperliquid lots are fractions of a coin."""
        lot_size = Decimal(str(self.contract_spec.lot_size))
        lots = (Decimal(str(quantity)) / lot_size).to_integral_value(rounding=rounding)
        on_grid = lots * lot_size
        if on_grid == on_grid.to_integral_value():
            return int(on_grid)
        return float(on_grid)

    def tick_at(self, price: float) -> float:
        """The exchange's price step at ``price``. Fixed on KuCoin; on
        Hyperliquid it grows with the price (five significant figures), so
        a price the exchange rounded is compared within its own step."""
        return tick_size_at_price(
            price,
            self.tick_size,
            self.price_precision,
            self.contract_spec.price_significant_figures,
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
            fills = self.futures_api.list_fills(
                self.exchange_symbol, str(order.order_id)
            )
        except Exception as exc:
            self.active_bot.add_log(
                f"Unable to load fill timestamp for order {order.order_id}: {exc}. "
                "Using the exchange update timestamp."
            )
            return resolved_fallback

        fill_timestamps = [fill.time for fill in fills if fill.time > 0]
        if fill_timestamps:
            return max(fill_timestamps) if last_fill else min(fill_timestamps)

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
            position = self.futures_api.get_position(self.exchange_symbol)
        except Exception as exc:
            self.active_bot.add_log(
                f"Could not refresh current position quantity from KuCoin: {exc}. "
                "Using the last confirmed quantity."
            )
        else:
            # None is a confirmed flat position. KuCoin reports whole
            # contracts, already on the lot grid.
            live_qty = position.quantity if position is not None else 0.0
            self.active_bot.deal.current_position_qty = live_qty
            if live_qty > 0:
                self.active_bot.deal.base_order_size = live_qty
            return live_qty

        if self.active_bot.deal.current_position_qty > 0:
            return self.active_bot.deal.current_position_qty
        return self.active_bot.deal.opening_qty

    def close_fill_missing(self) -> bool:
        """The position read flat and its closing fill is still being awaited."""
        return str(self.active_bot.id) in self.missing_close_fills

    def clear_missing_close_fill(self) -> None:
        self.missing_close_fills.pop(str(self.active_bot.id), None)

    def backfill_position_from_fills(self) -> BotModel:
        self.active_bot.add_log(
            "Position not found in exchange, cannot update size. ADL might have happened, or position might have been closed without bot's knowledge."
        )
        short = self.active_bot.position == Position.short
        closing_side = OrderSide.buy if short else OrderSide.sell
        order_side = "buy" if short else "sell"

        start_at = self.active_bot.deal.opening_timestamp
        now_ms = int(time() * 1000)

        # Fetch both sides so fees can be replaced from authoritative history,
        # rather than added again every time a flat position is reconciled.
        try:
            fills = self.futures_api.list_fills(
                self.exchange_symbol, start_at=start_at, end_at=now_ms
            )
        except ValueError as exc:
            raise BinbotErrors("Cannot backfill an incomplete exchange fill") from exc
        history: dict[str, Fill] = {}
        for fill in fills:
            if fill.symbol != self.exchange_symbol or fill.size <= 0 or fill.price <= 0:
                raise BinbotErrors("Cannot backfill an incomplete exchange fill")
            history[fill.trade_id] = fill
        closing_fills: dict[str, list[Fill]] = {}
        for fill in history.values():
            if fill.side == closing_side:
                closing_fills.setdefault(fill.order_id, []).append(fill)
        self.active_bot.add_log(
            f"Fetched fills history to check for position updates. Number of fills found: {len(history)}."
        )
        if closing_fills:
            self.clear_missing_close_fill()
            bot = self.active_bot
            intent = bot.deal.conditional_close_order
            if intent is not None and intent.order_id is None:
                # Submission can succeed even when its acknowledgement is lost.
                # Resolve ownership before an unmatched fill disables recovery.
                try:
                    details = self.futures_api.get_order(
                        self.exchange_symbol, client_oid=intent.client_oid
                    )
                    if (
                        details is None
                        or not same_client_oid(details.client_oid, intent.client_oid)
                        or details.symbol != self.exchange_symbol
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
                intent.order_id = details.order_id
                self.controller.save(bot)
            for order_id, executions in closing_fills.items():
                quantity = sum(fill.size for fill in executions)
                price = sum(fill.size * fill.price for fill in executions) / quantity
                executed_at = max(fill.time for fill in executions)
                order = next(
                    (row for row in bot.orders if str(row.order_id) == order_id), None
                )
                if order is None or order.qty != quantity:
                    owner = (
                        DealType(order.deal_type).value
                        if order is not None
                        else "no order"
                    )
                    known = [
                        f"{DealType(row.deal_type).value}={row.order_id}"
                        for row in bot.orders
                    ]
                    bot.add_log(
                        f"Closing fill under order {order_id} ({owner} of this bot): "
                        f"{quantity} at {price}. Recorded orders: {', '.join(known)}."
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
                        order_type=first.order_type or "market",
                        time_in_force="GTC",
                        pair=self.exchange_symbol,
                        timestamp=executed_at,
                        order_side=order_side,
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
                fill.size
                for executions in closing_fills.values()
                for fill in executions
            )
            self.active_bot.deal.total_commissions = sum(
                fill.fee for fill in history.values()
            )
            self.active_bot.deal.current_position_qty = 0
            self.active_bot.add_log(
                f"Position size updated from fills history. New size: {self.active_bot.deal.closing_qty}."
            )
            self.finalize_close()
            return self.active_bot

        else:
            bot_id = str(self.active_bot.id)
            first_miss_ms, misses = self.missing_close_fills.get(bot_id, (now_ms, 0))
            misses += 1
            if (
                misses < self.MISSING_CLOSE_FILL_ATTEMPTS
                or now_ms - first_miss_ms < self.MISSING_CLOSE_FILL_WINDOW_MS
            ):
                self.missing_close_fills[bot_id] = (first_miss_ms, misses)
                self.active_bot.add_log(
                    "Closing fill not in history yet; it will be checked again."
                )
                return self.active_bot
            self.clear_missing_close_fill()
            self.active_bot.add_log(
                "No fills found in history, cannot update position size. ADL might have happened, or position might have been closed without bot's knowledge."
            )
            self.active_bot.status = Status.error

        return self.active_bot

    def _is_take_profit_stop(self, order: ProtectiveOrder) -> bool:
        """The exchange stop order triggers on the take profit side of the price.

        A long's stop loss triggers downward and its take profit upward; a short
        is the reverse. Orders that do not report a direction are never the
        take profit.
        """
        take_profit_direction = (
            StopDirection.down
            if self.active_bot.position == Position.short
            else StopDirection.up
        )
        return order.trigger_direction == take_profit_direction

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
            stop_orders = self.futures_api.list_protective_orders(self.exchange_symbol)
        except Exception as exc:
            self.active_bot.add_log(f"Could not query exchange stop orders: {exc}")
            return False, None, None

        if not stop_orders:
            return True, None, None

        # The take profit is a stop order too, on the opposite side of the
        # price. Without an id, only the stop loss side is wanted.
        matching_orders: list[ProtectiveOrder] = [
            order for order in stop_orders if not self._is_take_profit_stop(order)
        ]
        if order_id is not None:
            matching_orders = [
                order for order in stop_orders if order.order_id == order_id
            ]

        if not matching_orders:
            return True, None, None

        for order in matching_orders:
            if order.trigger_price > 0:
                return True, order.trigger_price, order.size
        return True, None, None

    def place_conditional_close(
        self, stop_price: float, quantity: float, deal_type: DealType
    ) -> OrderModel | None:
        """Persist identity; resolve lost acknowledgements before conditional retry."""
        intent = self.active_bot.deal.conditional_close_order
        details: ExchangeOrder | None = None
        if intent is not None:
            details = (
                self.futures_api.get_order(
                    self.exchange_symbol, order_id=intent.order_id
                )
                if intent.order_id is not None
                else self.futures_api.get_order(
                    self.exchange_symbol, client_oid=intent.client_oid
                )
            )
            if details is None:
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
                order_id=details.order_id,
                client_oid=intent.client_oid,
                requested_qty=intent.requested_qty,
                stop_price=intent.stop_price,
                pair=self.exchange_symbol,
                order_type=OrderType.limit,
                time_in_force="GTC",
                order_side="buy"
                if self.active_bot.position == Position.short
                else "sell",
                price=details.avg_price,
                qty=details.filled_size,
                timestamp=details.created_at,
                status=finished_status(details),
                deal_type=intent.deal_type,
            )
        else:
            intent.not_found_count = 0
            intent.not_found_since_ms = 0
            self.controller.save(self.active_bot)
            short = self.active_bot.position == Position.short
            response = self.futures_api.place_futures_stop_limit_order(
                symbol=self.exchange_symbol,
                side=OrderSide.buy if short else OrderSide.sell,
                price=stop_limit_price(
                    intent.stop_price,
                    self.active_bot.position,
                    self.tick_size,
                ),
                size=intent.requested_qty,
                leverage=self.active_bot.futures_leverage,
                stop=StopDirection.up if short else StopDirection.down,
                stop_price=intent.stop_price,
                stop_price_type=TriggerPriceType.trade_price,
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
        if existing is None:
            self.active_bot.add_log(
                f"Placed {DealType(intent.deal_type).value} order {order.order_id}: "
                f"trigger={intent.stop_price}, size={intent.requested_qty}."
            )
        self.controller.save(self.active_bot)
        return order

    def log_balance(self, moment: str) -> None:
        """Record the account's balance on a Hyperliquid bot, to compare with
        the Hyperliquid app. Other exchanges get no extra request."""
        if getattr(self.active_bot, "exchange_id", None) != ExchangeId.HYPERLIQUID:
            return
        try:
            balance = self.futures_api.get_balance(self.fiat)
        except Exception:
            logging.warning("Could not read the balance %s", moment, exc_info=True)
            return
        self.active_bot.add_log(
            f"Balance {moment}: available={balance.available}, "
            f"equity={balance.equity} {self.fiat}."
        )
        self.controller.save(self.active_bot)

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
            known = self.futures_api.get_order(
                self.exchange_symbol, client_oid=intent.client_oid
            )
            if known is None:
                raise BinbotErrors(
                    f"Conditional close {intent.client_oid} is not known to the "
                    "exchange yet; deferring its cancellation"
                )
            intent.order_id = known.order_id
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
            order.order_id
            for order in self.futures_api.list_protective_orders(self.exchange_symbol)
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
            acknowledged = False
            if order_id in untriggered:
                acknowledged = order_id in self.futures_api.cancel_protective_orders(
                    self.exchange_symbol, [order_id]
                )
            else:
                details = self.futures_api.get_order(
                    self.exchange_symbol, order_id=order_id
                )
                if details is None:
                    raise BinbotErrors(
                        f"Conditional close {order_id} is not known to the exchange; "
                        "deferring replacement/exit"
                    )
                known_filled_quantity = max(known_filled_quantity, details.filled_size)
                if details.is_active:
                    acknowledged = self.futures_api.cancel_order(
                        self.exchange_symbol, order_id
                    )
            details = self.futures_api.get_order(
                self.exchange_symbol, order_id=order_id
            )
            if details is None:
                if not acknowledged:
                    raise BinbotErrors(
                        f"Conditional close {order_id} is not known to the exchange "
                        "and its cancellation was not acknowledged"
                    )
                # The detail endpoint can temporarily lose an untriggered stop
                # after cancellation. An acknowledgement alone is insufficient:
                # verify removal and check history for a fill racing the cancel.
                if any(
                    order.order_id == order_id
                    for order in self.futures_api.list_protective_orders(
                        self.exchange_symbol
                    )
                ):
                    raise BinbotErrors(
                        "Conditional close cancellation is not confirmed; deferring replacement/exit"
                    )
                filled_quantity, _, _ = self.futures_api.get_order_execution(
                    order_id, self.exchange_symbol
                )
            else:
                if details.is_active:
                    raise BinbotErrors(
                        "Conditional close cancellation is not confirmed; deferring replacement/exit"
                    )
                filled_quantity = details.filled_size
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

    def record_exchange_fees(self) -> bool:
        """Set a Hyperliquid bot's commissions to the fees of its own fills.

        Hyperliquid positions report no commission, unlike KuCoin's. Funding
        payments are not fills, so they are not part of this total.

        False when the fills could not be read. A completed bot is never read
        again, so the caller must then keep the bot open and retry.
        """
        bot = self.active_bot
        if getattr(bot, "exchange_id", None) != ExchangeId.HYPERLIQUID:
            return True
        order_ids = {str(order.order_id) for order in bot.orders}
        # Fills are never older than the first order; allow for clock skew.
        start_at = min(order.timestamp for order in bot.orders) - 60_000
        try:
            fills = self.futures_api.list_fills(
                self.exchange_symbol, start_at=int(start_at)
            )
        except Exception:
            logging.warning("Could not read fees of bot %s", bot.id, exc_info=True)
            return False
        bot.deal.total_commissions = sum(
            fill.fee for fill in fills if fill.order_id in order_ids
        )
        return True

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
        if not cleanup_complete or not self.record_exchange_fees():
            return False
        if not (
            self.recovery_source_enabled()
            and not bot.deal.recovery_cancelled
            and any(order.deal_type == DealType.stop_loss for order in closing_orders)
        ):
            bot.status = Status.completed
            self.log_balance("after the close")
        return True
