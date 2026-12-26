from time import time

from pybinbot import (
    BotModel,
    DealType,
    OrderModel,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    round_numbers,
    stop_limit_price,
)

from api.deals.futures.protective_orders import ProtectiveOrders
from api.deals.futures.utils import (
    TRAILING_STOP_REPLACE_COOLDOWN_MS,
    stop_loss_base_price,
    trailing_armed,
    trailing_stop_replace_on_cooldown,
)
from api.tools.price_grid import protective_stop_price


class StopLoss(ProtectiveOrders):
    """Native stop loss and trailing stop: placement, ratchet and reconciliation."""

    def should_replace_stop_loss_order(
        self,
        current_stop_price: float | None,
        new_stop_price: float,
        last_replace_ts_ms: int | None = None,
        cooldown_ms: int | None = None,
    ) -> bool:
        """
        Decide whether the on-exchange SL needs replacing.

        Replace only when:
          - we have a meaningful new price, and
          - either there's no current SL or the new one is *better* (a stop
            only ever moves toward the market), and
          - the move exceeds the min-move threshold, and
          - the cooldown since the last replace has elapsed.
        """
        if new_stop_price <= 0:
            return False

        if current_stop_price is None or current_stop_price <= 0:
            return True

        direction = self._direction_multiplier()
        directional_move = (new_stop_price - current_stop_price) * direction
        if directional_move <= 0:
            return False

        min_replace_move = max(
            abs(current_stop_price) * self.STOP_LOSS_REPLACE_MIN_MOVE_RATIO,
            self.tick_size * self.STOP_LOSS_REPLACE_MIN_TICKS,
        )
        if abs(directional_move) < min_replace_move:
            return False

        if last_replace_ts_ms and last_replace_ts_ms > 0:
            cooldown = (
                self.STOP_LOSS_REPLACE_COOLDOWN_MS
                if cooldown_ms is None
                else cooldown_ms
            )
            now_ms = int(time() * 1000)
            if now_ms - last_replace_ts_ms < cooldown:
                return False

        return True

    def tighten_armed_trail(self) -> None:
        """Apply the trailing deviation to an armed trail on a deal update.

        The new stop is measured from the current price and used only when it
        is closer to the market than the locked stop, which never loosens.
        """
        bot = self.active_bot
        if not trailing_armed(bot):
            return
        locked_price = bot.deal.stop_loss_price

        if bot.trailing and bot.trailing_deviation > 0:
            candidate = protective_stop_price(
                self.futures_api.get_ticker_price(self.exchange_symbol),
                bot.trailing_deviation,
                self._direction_multiplier(),
                self.tick_size,
            )
            if self.should_replace_stop_loss_order(locked_price, candidate):
                bot.deal.stop_loss_price = candidate
                bot.add_log(f"Trailing stop tightened from {locked_price}.")

        bot.add_log(f"Trailing stop stays armed at {bot.deal.stop_loss_price}.")

    def reconcile_exchange_sl(self, *, position_qty: float | None = None) -> None:
        """
        Reconcile the on-exchange emergency stop loss with what the bot
        thinks should be there.

        Cases handled:
          1. Bot expects SL but exchange has none — re-place (it was cancelled
             externally, expired, or never made it through).
          2. Exchange has an SL at a price that disagrees with the bot's
             local record — adopt the exchange price as truth (someone moved
             it manually) and only replace if it's now unsafe.
          3. Bot wants to ratchet SL closer to entry — only replace if the
             move is material and the cooldown has elapsed.

        Skipped when:
          - trailing has armed (`trailing_armed`); in that mode the broad
            emergency stop has been replaced by the exchange-native trailing
            stop and its dedicated reconciler owns further updates.
        """
        intent = self.active_bot.deal.conditional_close_order
        if intent is not None and intent.order_id is None:
            self.place_conditional_close(
                intent.stop_price, intent.requested_qty, intent.deal_type
            )
            return

        if self.awaiting_close_confirmation():
            return
        if trailing_armed(self.active_bot):
            self.reconcile_trailing_stop_loss(position_qty=position_qty)
            return
        if self.active_bot.stop_loss <= 0:
            return

        if (
            self.active_bot.deal.closing_qty > 0
            and self.active_bot.deal.current_position_qty == 0
        ):
            return
        if any(
            order.deal_type == DealType.stop_loss
            and order.qty > 0
            and order.client_oid is not None
            and order.status not in self.TERMINAL_STOP_ORDER_STATUSES
            for order in self.active_bot.orders
        ):
            return
        # Intended price
        if self.active_bot.deal.stop_loss_price <= 0:
            return

        exchange_ok, exchange_price, exchange_qty = self._exchange_stop_loss_details()
        if not exchange_ok:
            # API blip — we don't know what's on the exchange. Bail out and
            # try again next tick rather than risk cancelling/duplicating
            # a still-valid emergency SL.
            return

        bot_known_price, last_replace_ts_ms, _ = self._bot_known_stop_order(
            DealType.stop_loss, self.active_bot.deal.stop_loss_price
        )
        expected_qty = (
            position_qty
            if position_qty is not None
            else self.current_position_quantity()
        )

        # Case 1: exchange confirmed no SL exists — re-place.
        if exchange_price is None:
            if self.stop_limit_awaiting_fill():
                return
            if bot_known_price is not None:
                self.active_bot.add_log(
                    "Exchange SL missing — re-placing emergency stop."
                )
            self.cancel_current_sl()  # cleans local stale records, no-op on empty
            self.place_stop_loss(position_qty=position_qty)
            return

        quantity_changed = (
            exchange_qty is not None and exchange_qty != expected_qty
        ) or (
            position_qty is not None
            and any(
                order.deal_type == DealType.stop_loss
                and order.status not in self.TERMINAL_STOP_ORDER_STATUSES
                and (order.requested_qty if order.requested_qty > 0 else order.qty)
                != expected_qty
                for order in self.active_bot.orders
            )
        )
        if expected_qty > 0 and quantity_changed:
            self.active_bot.add_log(
                f"Exchange SL quantity drift detected: stop={exchange_qty} "
                f"contracts, current position={expected_qty}; replacing."
            )
            self.cancel_current_sl()
            self.place_stop_loss(position_qty=expected_qty)
            return

        # Case 2: exchange disagrees with our local record. Log the drift,
        # but keep the bot's freshly-ratcheted target (already computed into
        # deal.stop_loss_price by recompute_derived_prices) intact so Case 3
        # can judge it against the exchange price below. Overwriting it here
        # would make current_stop_price == new_stop_price in Case 3 and
        # permanently disable the ratchet the first time drift is seen.
        ratcheted_target = self.active_bot.deal.stop_loss_price
        if bot_known_price is not None and abs(
            exchange_price - bot_known_price
        ) > self.tick_at(exchange_price):
            self.active_bot.add_log(
                f"Exchange SL drift detected: bot={bot_known_price} exchange={exchange_price}; trusting exchange."
            )

        # Case 3: ratchet — replace only if materially better and not on cooldown.
        if self.should_replace_stop_loss_order(
            current_stop_price=exchange_price,
            new_stop_price=ratcheted_target,
            last_replace_ts_ms=last_replace_ts_ms,
        ):
            self.cancel_current_sl()
            self.place_stop_loss()
        else:
            # Not replacing — the exchange price is what's actually
            # protecting the position, so adopt it as truth. It is already
            # on KuCoin's tick grid.
            self.active_bot.deal.stop_loss_price = exchange_price

    def place_stop_loss(self, position_qty: float | None = None) -> None:
        if self.active_bot.stop_loss <= 0 or self.awaiting_close_confirmation():
            return

        direction = self._direction_multiplier()
        stop_price = self.active_bot.deal.stop_loss_price
        if stop_price <= 0:
            stop_price = protective_stop_price(
                stop_loss_base_price(self.active_bot),
                self.active_bot.stop_loss,
                direction,
                self.tick_size,
            )

        short = self.active_bot.position == Position.short
        side = OrderSide.buy if short else OrderSide.sell
        order_side = "buy" if short else "sell"

        qty = (
            position_qty
            if position_qty is not None and position_qty > 0
            else self.current_position_quantity()
        )
        if qty <= 0:
            self.active_bot.add_log(
                "Stop loss was not placed because no current or historical "
                "position quantity is available."
            )
            return

        intent = self.active_bot.deal.conditional_close_order
        if (
            intent is not None
            and intent.order_id is not None
            and any(
                str(order.order_id) == intent.order_id
                and order.status in self.TERMINAL_STOP_ORDER_STATUSES
                for order in self.active_bot.orders
            )
        ):
            self.active_bot.deal.conditional_close_order = None
            self.controller.save(self.active_bot)

        # Adopt matching protection already on the exchange. New submissions
        # persist their clientOid before placing an order, so a lost response
        # can be recovered without creating another identity.
        try:
            exchange_stop_orders = self.futures_api.list_protective_orders(
                self.exchange_symbol
            )
        except Exception:
            exchange_stop_orders = []
        for exchange_order in exchange_stop_orders:
            exchange_price = exchange_order.trigger_price
            exchange_qty = exchange_order.size
            if self._is_take_profit_stop(exchange_order):
                continue
            if abs(exchange_price - stop_price) > self.tick_at(exchange_price):
                continue
            # An explicit fill quantity must not adopt a stop whose size the
            # exchange has omitted; that does not confirm full protection.
            if exchange_qty is None and position_qty is not None:
                continue
            if exchange_qty is not None and exchange_qty != qty:
                continue
            if exchange_order.side != side:
                continue
            if exchange_order.reduce_only is False:
                continue

            exchange_order_id = exchange_order.order_id
            if not any(
                str(local_order.order_id) == exchange_order_id
                and local_order.status not in self.TERMINAL_STOP_ORDER_STATUSES
                for local_order in self.active_bot.orders
            ):
                self.active_bot.orders.append(
                    OrderModel(
                        timestamp=exchange_order.created_at or int(time() * 1000),
                        order_id=exchange_order_id,
                        deal_type=DealType.stop_loss,
                        pair=self.exchange_symbol,
                        order_side=order_side,
                        order_type=OrderType.limit,
                        price=0,
                        stop_price=stop_price,
                        requested_qty=exchange_qty if exchange_qty is not None else qty,
                        qty=0,
                        client_oid=exchange_order.client_oid,
                        time_in_force="GTC",
                        status=OrderStatus.NEW,
                    )
                )
            client_oid = exchange_order.client_oid
            identifier = (
                f"{exchange_order_id} (clientOid {client_oid})"
                if client_oid
                else exchange_order_id
            )
            self.active_bot.add_log(
                f"Reused matching KuCoin stop order {identifier} instead of "
                "placing a duplicate."
            )
            self.active_bot.deal.stop_loss_price = stop_price
            return

        order_model = self.place_conditional_close(stop_price, qty, DealType.stop_loss)
        if order_model is None:
            return
        self.active_bot.deal.stop_loss_price = stop_price

        if order_model.status == OrderStatus.FILLED:
            self.active_bot.add_log(
                "Native stop has execution activity; awaiting position/fill reconciliation."
            )
            self.controller.save(self.active_bot)
            return

        limit_price = stop_limit_price(
            stop_price,
            self.active_bot.position,
            self.tick_size,
        )
        self.controller.update_logs(
            bot=self.active_bot,
            log_message=f"Stop-limit set @ {stop_price}, limit {limit_price}",
        )

    def stop_limit_awaiting_fill(self) -> bool:
        """The native stop triggered and its limit order still rests unfilled.

        KuCoin removes a triggered stop from the stop-order list, so the
        reconcilers must not read its absence as missing protection.
        """
        intent = self.active_bot.deal.conditional_close_order
        if intent is None or intent.order_id is None:
            return False
        details = self.futures_api.get_order(
            self.exchange_symbol, order_id=intent.order_id
        )
        if details is None:
            return False
        return bool(details.triggered and details.is_active)

    def stop_limit_missed(
        self, closed_candle_close: float, closed_candle_close_time_ms: int
    ) -> bool:
        """A closed candle settled beyond the native stop's limit price.

        The stop-limit then cannot fill until the price comes back, so the
        position needs a market close. Wicks alone never count: only a closed
        candle beyond the limit does, and only one that closed after KuCoin
        accepted the stop. A candle that closed before the stop existed (for
        example before a breakout entry or a fresh trailing stop) says
        nothing about this order.
        """
        intent = self.active_bot.deal.conditional_close_order
        if intent is None or intent.order_id is None or closed_candle_close <= 0:
            return False
        stop_order = next(
            (
                order
                for order in self.active_bot.orders
                if str(order.order_id) == intent.order_id
            ),
            None,
        )
        if stop_order is None or closed_candle_close_time_ms <= stop_order.timestamp:
            return False
        limit_price = stop_limit_price(
            intent.stop_price,
            self.active_bot.position,
            self.tick_size,
        )
        return (closed_candle_close - limit_price) * self._direction_multiplier() < 0

    def last_trailing_stop_replace_ts_ms(self) -> int | None:
        _, ts, _ = self._bot_known_stop_order(
            DealType.trailing_profit, self.active_bot.deal.stop_loss_price
        )
        return ts

    def place_trailing_stop_loss(
        self, repurchase_multiplier: float = 1, *, position_qty: float | None = None
    ) -> BotModel | None:
        """
        Place the closing position (stop loss in Kucoin) when the bot (long or short) is
        in a profitable position

        This only places the stop loss order at the exchange, the actual bot status and deal parameters will be updated when the order is filled and the streaming worker reconciles the actual fills (futures_position.order_updates)
        """

        intent = self.active_bot.deal.conditional_close_order
        if intent is not None and intent.order_id is None:
            self.place_conditional_close(
                intent.stop_price, intent.requested_qty, intent.deal_type
            )
            return self.active_bot

        if position_qty is None:
            position = self.futures_api.get_position(self.exchange_symbol)
            if position is None:
                self.active_bot = self.backfill_position_from_fills()
                return self.active_bot
            position_qty = position.quantity

        qty = round_numbers(position_qty * repurchase_multiplier, 8)
        intended_price = self.active_bot.deal.stop_loss_price
        _, last_replace_ts_ms, trailing_order_id = self._bot_known_stop_order(
            DealType.trailing_profit, self.active_bot.deal.stop_loss_price
        )
        exchange_ok, exchange_price, exchange_qty = self._exchange_stop_loss_details(
            order_id=trailing_order_id
        )
        if not exchange_ok:
            return self.active_bot
        if exchange_price is None and self.stop_limit_awaiting_fill():
            return self.active_bot
        quantity_changed = (exchange_qty is not None and exchange_qty != qty) or any(
            str(order.order_id) == trailing_order_id
            and (order.requested_qty if order.requested_qty > 0 else order.qty) != qty
            for order in self.active_bot.orders
        )
        if quantity_changed and exchange_price is not None:
            # Resizing protection must never loosen a tighter exchange stop.
            direction = self._direction_multiplier()
            if (exchange_price - intended_price) * direction > 0:
                intended_price = exchange_price
                self.active_bot.deal.stop_loss_price = exchange_price
        if exchange_ok and not quantity_changed:
            if exchange_price is None and trailing_stop_replace_on_cooldown(
                last_replace_ts_ms
            ):
                return self.active_bot
            if exchange_price is not None and not self.should_replace_stop_loss_order(
                current_stop_price=exchange_price,
                new_stop_price=intended_price,
                last_replace_ts_ms=last_replace_ts_ms,
                cooldown_ms=TRAILING_STOP_REPLACE_COOLDOWN_MS,
            ):
                direction = self._direction_multiplier()
                if (exchange_price - intended_price) * direction > 0:
                    self.active_bot.deal.stop_loss_price = exchange_price
                    self.controller.save(self.active_bot)
                return self.active_bot

        action = "buy" if self.active_bot.position == Position.short else "sell"
        self.controller.update_logs(
            f"Dispatching futures {action} order for trailing profit...",
            self.active_bot,
        )

        self.cancel_current_sl(
            deal_type=DealType.trailing_profit
            if trailing_order_id is not None
            else None
        )

        order_data = self.place_conditional_close(
            self.active_bot.deal.stop_loss_price, qty, DealType.trailing_profit
        )
        if order_data is None:
            return self.active_bot

        if order_data.status == OrderStatus.FILLED:
            self.active_bot.add_log(
                "Trailing stop filled; waiting for position and execution reconciliation"
            )
        elif order_data.status == OrderStatus.NEW:
            self.active_bot.add_log(
                f"Trailing stop armed on exchange with status {order_data.status}"
            )
        else:
            self.active_bot.add_log(
                f"Trailing stop placement returned status {order_data.status}; verify exchange order state"
            )

        self.controller.save(self.active_bot)
        return self.active_bot

    def reconcile_trailing_stop_loss(
        self, *, position_qty: float | None = None
    ) -> None:
        """
        Re-place an armed futures trailing stop if the exchange no longer has
        a stop order. The bot-side trailing price is the intended exit once
        trailing has armed.
        """
        if not trailing_armed(self.active_bot):
            return
        intended_price = self.active_bot.deal.stop_loss_price

        _, last_replace_ts_ms, trailing_order_id = self._bot_known_stop_order(
            DealType.trailing_profit, self.active_bot.deal.stop_loss_price
        )
        exchange_ok, exchange_price, exchange_qty = self._exchange_stop_loss_details(
            order_id=trailing_order_id
        )
        if not exchange_ok:
            return
        if exchange_price is None and self.stop_limit_awaiting_fill():
            return

        quantity_changed = (
            exchange_qty is not None
            and exchange_qty
            != (
                position_qty
                if position_qty is not None
                else self.current_position_quantity()
            )
        ) or (
            position_qty is not None
            and any(
                str(order.order_id) == trailing_order_id
                and (order.requested_qty if order.requested_qty > 0 else order.qty)
                != position_qty
                for order in self.active_bot.orders
            )
        )
        if quantity_changed:
            self.active_bot.add_log(
                "Exchange trailing SL quantity changed; resizing full-position protection."
            )
            self.place_trailing_stop_loss(position_qty=position_qty)
            return

        if exchange_price is None and trailing_stop_replace_on_cooldown(
            last_replace_ts_ms
        ):
            return

        if exchange_price is not None and not self.should_replace_stop_loss_order(
            current_stop_price=exchange_price,
            new_stop_price=intended_price,
            last_replace_ts_ms=last_replace_ts_ms,
            cooldown_ms=TRAILING_STOP_REPLACE_COOLDOWN_MS,
        ):
            return

        reason = (
            "missing"
            if exchange_price is None
            else f"at {exchange_price}, expected {intended_price}"
        )
        self.active_bot.add_log(
            f"Exchange trailing SL {reason} — re-placing trailing stop."
        )
        self.place_trailing_stop_loss(position_qty=position_qty)
