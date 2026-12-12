from uuid import NAMESPACE_OID, uuid5


from kucoin_universal_sdk.generate.futures.order.model_add_order_req import AddOrderReq
from kucoin_universal_sdk.model.common import RestError
from pybinbot import (
    DealType,
    OrderBase,
    OrderModel,
    OrderStatus,
    OrderType,
    Position,
)

from api.exchange_apis.kucoin.futures.protective_orders import is_order_not_found
from api.exchange_apis.kucoin.futures.stop_loss import StopLoss


class TakeProfit(StopLoss):
    """Native fixed take profit: a reduce-only conditional limit order."""

    def open_take_profit_orders(self) -> list[OrderModel]:
        return [
            order
            for order in self.active_bot.orders
            if order.deal_type == DealType.take_profit
            and order.status not in self.TERMINAL_STOP_ORDER_STATUSES
        ]

    def place_take_profit(self, qty: float) -> None:
        """Place the native fixed take profit: a reduce-only conditional limit.

        It triggers when the trade price reaches ``deal.take_profit_price`` and
        then rests as a limit order at that price, so it fills at the target or
        better. Only used when trailing is off.

        The clientOid is derived from the bot, the number of take profit orders
        it has already placed, the size and the target. A lost acknowledgement
        therefore finds the same order on the next attempt, and a replacement
        never reuses the identity of a cancelled order. Only
        ``reconcile_take_profit`` calls this, after deciding a new order is due.
        """
        bot = self.active_bot
        target = bot.deal.take_profit_price
        short = bot.position == Position.short
        placed_before = sum(
            1 for order in bot.orders if order.deal_type == DealType.take_profit
        )
        client_oid = str(
            uuid5(NAMESPACE_OID, f"{bot.id}:take_profit:{placed_before}:{qty}:{target}")
        )
        try:
            details = self.kucoin_futures_api.retrieve_order_by_client_oid(client_oid)
        except RestError as exc:
            if not is_order_not_found(exc):
                raise
            details = None

        if details is None:
            response = self.kucoin_futures_api.place_futures_order(
                symbol=self.kucoin_symbol,
                side=AddOrderReq.SideEnum.BUY if short else AddOrderReq.SideEnum.SELL,
                order_type=OrderType.limit,
                price=target,
                size=qty,
                leverage=bot.futures_leverage,
                stop=AddOrderReq.StopEnum.DOWN if short else AddOrderReq.StopEnum.UP,
                stop_price=target,
                stop_price_type=AddOrderReq.StopPriceTypeEnum.TRADE_PRICE,
                reduce_only=True,
                client_oid=client_oid,
            )
        else:
            response = OrderBase(
                order_id=str(details.id),
                pair=self.kucoin_symbol,
                order_type=OrderType.limit,
                time_in_force="GTC",
                order_side="buy" if short else "sell",
                price=float(details.avg_deal_price or 0),
                qty=float(details.filled_size or 0),
                timestamp=int(details.created_at or 0),
                status=OrderStatus.map_from_kucoin_status(details.status.value),
                deal_type=DealType.take_profit,
            )
        response.deal_type = DealType.take_profit
        response.client_oid = client_oid
        response.requested_qty = qty
        response.stop_price = target
        if response.status == OrderStatus.FILLED and response.qty <= 0:
            response.status = OrderStatus.CANCELED
        order = OrderModel(**response.model_dump())
        bot.orders = [
            row for row in bot.orders if str(row.order_id) != str(order.order_id)
        ] + [order]
        bot.add_log(f"Take profit set @ {target} for {qty} contracts")
        self.controller.save(bot)

    def reconcile_take_profit(self) -> None:
        """Keep exactly one native take profit matching what the bot expects.

        A fixed take profit applies once the entry has filled and only while
        trailing is off. Otherwise, or once the position is gone, any resting
        take profit is cancelled. While it applies:
          1. no live order: place one;
          2. the order is gone from the exchange without a fill: place again;
          3. its price or size differs from the target and position: replace it.
        A triggered order leaves the stop list while its limit rests, so its
        price and size are read from the order itself; absence from the list
        alone is never read as missing protection.

        The filled entry, not the bot status, decides: open_deal reconciles a
        just-filled entry before it promotes the bot from pending to active.
        """
        bot = self.active_bot
        open_orders = self.open_take_profit_orders()
        wanted = (
            bot.deal.opening_price > 0
            and not bot.trailing
            and bot.take_profit > 0
            and bot.deal.take_profit_price > 0
            and not self.awaiting_close_confirmation()
            and not (bot.deal.closing_qty > 0 and bot.deal.current_position_qty == 0)
        )
        if not wanted:
            if open_orders:
                self.cancel_current_sl(deal_type=DealType.take_profit)
            return

        qty = self.current_position_quantity()
        if qty <= 0:
            return
        if not open_orders:
            self.place_take_profit(qty)
            return

        order = open_orders[-1]
        exchange_ok, exchange_price, exchange_qty = self._exchange_stop_loss_details(
            str(order.order_id)
        )
        if not exchange_ok:
            return
        if exchange_price is None:
            try:
                details = self.kucoin_futures_api.retrieve_order(str(order.order_id))
            except RestError as exc:
                if not is_order_not_found(exc):
                    raise
                details = None
            if details is not None and float(details.filled_size or 0) > 0:
                # Filling or filled: order_updates owns it.
                return
            if details is None or not details.is_active:
                bot.add_log("Exchange take profit missing; placing it again.")
                order.status = OrderStatus.CANCELED
                self.controller.save(bot)
                self.place_take_profit(qty)
                return
            # Triggered: the limit rests outside the stop list. Check it like
            # an untriggered order, so a changed target replaces it.
            exchange_price = float(details.price or 0)
            exchange_qty = float(details.size) if details.size is not None else None

        if abs(exchange_price - bot.deal.take_profit_price) > self.tick_size or (
            exchange_qty is not None and exchange_qty != qty
        ):
            bot.add_log(
                f"Take profit drift detected: exchange {exchange_price} x "
                f"{exchange_qty}, expected {bot.deal.take_profit_price} x {qty}; "
                "replacing."
            )
            self.cancel_current_sl(deal_type=DealType.take_profit)
            self.place_take_profit(qty)
