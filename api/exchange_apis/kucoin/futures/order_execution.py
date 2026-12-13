from time import sleep


from kucoin_universal_sdk.generate.futures.order.model_add_order_req import AddOrderReq
from pybinbot import (
    BinbotErrors,
    BotModel,
    DealType,
    EntryMode,
    OrderBase,
    OrderModel,
    OrderStatus,
    OrderType,
    Status,
    ceil_price_to_tick,
    floor_price_to_tick,
)

from api.exchange_apis.kucoin.futures.liquidity import load_futures_order_book
from api.tools.utils import submission_guard
from api.exchange_apis.kucoin.futures.take_profit import TakeProfit


class OrderExecution(TakeProfit):
    """
    KuCoin futures order execution for one bot: closing the position.

    Protection lives in the classes it extends: ProtectiveOrders (shared
    plumbing), StopLoss (stop loss and trailing stop) and TakeProfit.
    KucoinPositionDeal extends this class with deal and position logic.
    """

    def _actual_fill(self, order: OrderBase | None) -> tuple[float, float]:
        """Best-effort real (filled_qty, avg_price) for a just-placed order.

        Query the order and then its fills first. If neither confirms execution,
        retain positive executed quantity and price from a terminal submission
        response, including partial fills with a canceled remainder. Returns
        zero quantity when execution is unconfirmed; callers decide how to proceed.
        """
        if not order or not order.order_id:
            return 0.0, 0.0
        try:
            details = self.kucoin_futures_api.retrieve_order(str(order.order_id))
            filled_qty = float(details.filled_size or 0)
            avg_price = float(details.avg_deal_price or 0)
            if filled_qty > 0 and avg_price > 0:
                return filled_qty, avg_price
        except Exception:
            pass

        try:
            fills = self.kucoin_futures_api.get_fills(order_id=str(order.order_id))
            matching_fills = [
                fill
                for fill in (fills.items or [])
                if str(fill.order_id) == str(order.order_id)
                and float(fill.size or 0) > 0
                and float(fill.price or 0) > 0
            ]
            filled_qty = sum(float(fill.size) for fill in matching_fills)
            if filled_qty > 0:
                fill_notional = sum(
                    float(fill.size) * float(fill.price) for fill in matching_fills
                )
                return filled_qty, fill_notional / filled_qty
        except Exception:
            pass

        if (
            order.status in {OrderStatus.FILLED, OrderStatus.CANCELED}
            and order.qty > 0
            and order.price > 0
        ):
            return order.qty, order.price
        return 0.0, order.price

    def _close_with_market_fallback(
        self, side: AddOrderReq.SideEnum, qty: int, *, market_only: bool = False
    ) -> list[tuple[OrderBase, float, float]]:
        """Cross the spread with an IOC limit at the 1-tick matching-engine
        price first (better fill than a market order when the book has the
        depth); whatever doesn't fill immediately is guaranteed closed with
        a market order for the residual qty, so this always fully closes.

        Market-only exits skip the IOC leg and use the same fill confirmation.
        Returns every leg that actually filled as (order, filled_qty,
        avg_price) — both legs when the IOC only partially fills — so the
        caller can record every fill and compute a true weighted-average
        close price instead of only the last order placed.
        """
        fills: list[tuple[OrderBase, float, float]] = []
        limit_filled_qty = 0.0
        if not market_only:
            try:
                book = load_futures_order_book(
                    self.kucoin_futures_api, self.kucoin_symbol
                )
                tick_size = self.tick_size
                # Cross the spread by one tick from the best opposite level.
                limit_price = (
                    ceil_price_to_tick(book.asks[0].price + tick_size, tick_size)
                    if side == AddOrderReq.SideEnum.BUY
                    else floor_price_to_tick(book.bids[0].price - tick_size, tick_size)
                )
                limit_order = self.kucoin_futures_api.place_futures_order(
                    symbol=self.kucoin_symbol,
                    side=side,
                    size=qty,
                    price=limit_price,
                    leverage=self.active_bot.futures_leverage,
                    order_type=OrderType.limit,
                    reduce_only=True,
                    time_in_force=AddOrderReq.TimeInForceEnum.IMMEDIATE_OR_CANCEL,
                )
                sleep(self.CLOSE_ALL_FILL_CHECK_SLEEP_S)
                limit_filled_qty, limit_avg_price = self._actual_fill(limit_order)
                limit_filled_qty = min(limit_filled_qty, float(qty))
                if limit_filled_qty > 0:
                    fills.append((limit_order, limit_filled_qty, limit_avg_price))
            except Exception as error:
                self.active_bot.add_log(
                    "IOC close leg unavailable; sending the full residual as a "
                    f"reduce-only market order ({error})."
                )

        remaining_qty = qty - limit_filled_qty
        if remaining_qty <= 0:
            return fills

        market_order = self.kucoin_futures_api.place_futures_order(
            symbol=self.kucoin_symbol,
            side=side,
            size=int(round(remaining_qty)),
            leverage=self.active_bot.futures_leverage,
            order_type=OrderType.market,
            reduce_only=True,
        )
        sleep(self.CLOSE_ALL_FILL_CHECK_SLEEP_S)
        market_filled_qty, market_avg_price = self._actual_fill(market_order)
        if market_filled_qty <= 0:
            raise RuntimeError(
                "Reduce-only market close was submitted but its fill could not be "
                "confirmed; leaving the bot open for exchange-fill reconciliation."
            )
        market_filled_qty = min(market_filled_qty, remaining_qty)
        fills.append((market_order, market_filled_qty, market_avg_price))
        return fills

    def close_all(
        self,
        algorithmic_close: bool = False,
        *,
        deal_type: DealType = DealType.panic_close,
        market_only: bool = False,
    ) -> BotModel:
        """
        Closes all open positions and cancels all orders.
        To be used also for panic selling from terminal.

        Tries a spread-crossing limit order first for a better fill; any
        amount that doesn't fill immediately is closed with a market order
        for whatever qty is left. ``market_only`` skips the limit leg.
        """
        if self.active_bot.entry_mode == EntryMode.conditional_limit:
            # Reload under the same lock as submission before claiming that a
            # waiting candidate is stopped. A stale request may have lost the race.
            with submission_guard(self.active_bot.id) as (bot, _session):
                self.active_bot = bot
                if (
                    bot.entry_mode == EntryMode.conditional_limit
                    and bot.deal.entry_client_oid is None
                    and not bot.orders
                    and bot.deal.opening_timestamp == 0
                    and bot.deal.opening_qty == 0
                    and bot.deal.current_position_qty == 0
                ):
                    bot.status = Status.closed
                    bot.deal.recovery_cancelled = True
                    bot.add_log(
                        "Conditional entry closed: deactivated before submission"
                    )
                    self.controller.save(bot)
                    return bot
                if bot.status == Status.pending:
                    raise BinbotErrors(
                        "Conditional entry submission has started; deactivation is "
                        "not confirmed. Reconcile the entry order before retrying."
                    )
        if algorithmic_close:
            deal_type = DealType.algorithmic_close
        if (
            deal_type != DealType.stop_loss
            and self.active_bot.recovery_params is not None
        ):
            self.active_bot.deal.recovery_cancelled = True
            self.controller.save(self.active_bot)
        if self.active_bot.deal.conditional_close_order is not None or any(
            order.deal_type in {DealType.stop_loss, DealType.trailing_profit}
            and order.status not in self.TERMINAL_STOP_ORDER_STATUSES
            for order in self.active_bot.orders
        ):
            self.cancel_current_sl()
        if self.open_take_profit_orders():
            if any(
                str(row.order_id) == f"pending:{row.client_oid}"
                for row in self.open_take_profit_orders()
            ):
                self.active_bot.add_log(
                    "Take profit acknowledgement is pending; continuing the emergency exit "
                    "after stop-loss cancellation. order_updates will reconcile and clean up the take profit."
                )
            else:
                try:
                    self.cancel_current_sl(deal_type=DealType.take_profit)
                except Exception as error:
                    self.active_bot.add_log(
                        f"Take profit cancellation unconfirmed ({error}); continuing the emergency exit. "
                        "order_updates will finish native protection cleanup."
                    )
        if self.active_bot.deal.position_size_order is not None:
            # Stop recovery before cancelling: a restart must never replay an
            # uncertain increase after the position's protective exit.
            self.active_bot.dynamic_position_sizing = False
            self.controller.save(
                self.active_bot, configuration_fields={"dynamic_position_sizing"}
            )
            self.kucoin_futures_api.cancel_all_futures_orders(self.kucoin_symbol)
        position = self.kucoin_futures_api.get_futures_position(self.kucoin_symbol)

        if position and float(position.current_qty) != 0:
            position_qty = float(position.current_qty)
            qty = abs(int(position_qty))
            close_side = (
                AddOrderReq.SideEnum.BUY
                if position_qty < 0
                else AddOrderReq.SideEnum.SELL
            )
            fills = self._close_with_market_fallback(
                close_side, qty, market_only=market_only
            )

            total_filled_qty = 0.0
            weighted_notional = 0.0
            for order, filled_qty, avg_price in fills:
                order_dict = order.model_dump()
                order_dict["qty"] = filled_qty
                order_dict["price"] = avg_price
                order_model = OrderModel(**order_dict)
                order_model.deal_type = deal_type
                self.active_bot.orders.append(order_model)
                total_filled_qty += filled_qty
                weighted_notional += filled_qty * avg_price

            if total_filled_qty < qty:
                raise RuntimeError(
                    "Futures close did not confirm the full exchange position: "
                    f"confirmed={total_filled_qty}, expected={qty}."
                )

            # A native stop, trailing stop or take profit that partially filled
            # before this close is part of the same exit; blend it in so
            # closing_price reflects every fill.
            close_order_ids = {str(order.order_id) for order, _, _ in fills}
            for row in self.active_bot.orders:
                if (
                    row.deal_type
                    in {
                        DealType.stop_loss,
                        DealType.trailing_profit,
                        DealType.take_profit,
                    }
                    and str(row.order_id) not in close_order_ids
                    and row.qty > 0
                    and row.price > 0
                ):
                    total_filled_qty += row.qty
                    weighted_notional += row.qty * row.price

            # Both legs recorded and blended into a single weighted-average
            # close — a partial IOC fill plus market-fallback residual must
            # not be reported (and downstream-PnL'd) as if the entire
            # position closed at only the last order's price.
            self.active_bot.deal.closing_qty = (
                total_filled_qty if total_filled_qty > 0 else qty
            )
            self.active_bot.deal.closing_price = (
                weighted_notional / total_filled_qty if total_filled_qty > 0 else 0.0
            )
            self.active_bot.deal.closing_timestamp = max(
                order.timestamp for order, _, _ in fills
            )
            self.active_bot.deal.current_position_qty = 0
            # Same rule as a native stop fill: a recovery source stays open so
            # the streaming lifecycle can open its recovery leg.
            if not (
                deal_type == DealType.stop_loss
                and self.active_bot.recovery_params is not None
                and self.recovery_source_enabled()
            ):
                self.active_bot.status = Status.completed
            self.cleanup_native_protection_after_close()
            self.controller.update_logs(
                bot=self.active_bot,
                log_message=f"Futures position closed successfully ({deal_type.value})",
            )

        elif (
            self.active_bot.status == Status.completed
            and self.active_bot.deal.closing_price > 0
        ):
            # A native stop already recorded the close; do not aggregate old
            # partial reductions into it when retiring a pending increase.
            self.cleanup_native_protection_after_close()
        elif (
            not self.active_bot.orders
            and self.active_bot.deal.opening_timestamp == 0
            and self.active_bot.deal.opening_qty == 0
        ):
            self.active_bot.add_log(
                "No futures position, entry order, or opening fill exists; "
                "skipping fill-history reconciliation."
            )
        else:
            self.active_bot = self.backfill_position_from_fills()

        self.controller.save(self.active_bot)
        return self.active_bot
