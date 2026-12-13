from uuid import NAMESPACE_OID, uuid5
from time import time


from kucoin_universal_sdk.generate.futures.order.model_add_order_req import AddOrderReq
from kucoin_universal_sdk.model.common import RestError
from pybinbot import (
    DealType,
    OrderModel,
    OrderStatus,
    OrderType,
    Position,
)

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

        Persist the client ID, original size and target in the order row before
        submission. Until KuCoin acknowledges it, order_id is pending:<clientOid>.
        A retry resolves that row before sizing another order, even after a
        partial fill has reduced the live position.
        """
        bot = self.active_bot
        target = bot.deal.take_profit_price
        if bot.trailing or bot.take_profit <= 0:
            bot.add_log(
                "Take profit submission skipped: fixed take profit is disabled."
            )
            self.controller.save(bot)
            return
        order = next(
            (
                row
                for row in bot.orders
                if row.deal_type == DealType.take_profit
                and row.status not in self.TERMINAL_STOP_ORDER_STATUSES
                and str(row.order_id) == f"pending:{row.client_oid}"
            ),
            None,
        )
        new_submission = order is None
        if order is None:
            placed_before = sum(
                1 for row in bot.orders if row.deal_type == DealType.take_profit
            )
            client_oid = str(
                uuid5(
                    NAMESPACE_OID,
                    f"{bot.id}:take_profit:{placed_before}:{qty}:{target}",
                )
            )
            order = OrderModel(
                order_id=f"pending:{client_oid}",
                client_oid=client_oid,
                requested_qty=qty,
                stop_price=target,
                pair=self.kucoin_symbol,
                order_type=OrderType.limit,
                time_in_force="GTC",
                order_side="buy" if bot.position == Position.short else "sell",
                price=0,
                qty=0,
                status=OrderStatus.NEW,
                timestamp=int(time() * 1000),
                deal_type=DealType.take_profit,
            )
            bot.orders.append(order)
        if order.stop_price != target:
            bot.add_log(
                f"Take profit update deferred: submitted target {order.stop_price}, "
                f"requested target {target}; activate again after order_updates resolves the acknowledgement."
            )
            self.controller.save(bot)
            return
        order.timestamp = int(time() * 1000)
        self.controller.save(bot)
        short = bot.position == Position.short
        try:
            response = self.kucoin_futures_api.place_futures_order(
                symbol=self.kucoin_symbol,
                side=AddOrderReq.SideEnum.BUY if short else AddOrderReq.SideEnum.SELL,
                order_type=OrderType.limit,
                price=order.stop_price,
                size=order.requested_qty,
                leverage=bot.futures_leverage,
                stop=AddOrderReq.StopEnum.DOWN if short else AddOrderReq.StopEnum.UP,
                stop_price=order.stop_price,
                stop_price_type=AddOrderReq.StopPriceTypeEnum.TRADE_PRICE,
                reduce_only=True,
                client_oid=order.client_oid,
            )
        except Exception as error:
            if isinstance(error, RestError):
                code = str(error.response.code)
                if new_submission and (
                    code.startswith(("3", "4"))
                    or code in {"100001", "100003", "100004", "100005"}
                ):
                    order.status = OrderStatus.REJECTED
            bot.add_log(
                f"Take profit submission {'rejected' if order.status == OrderStatus.REJECTED else 'unconfirmed'}: {error}. "
                "Stop-loss protection remains independent; order_updates owns any pending acknowledgement."
            )
            self.controller.save(bot)
            return
        order.order_id = response.order_id
        order.status = OrderStatus.NEW
        bot.add_log(
            f"Take profit submitted @ {order.stop_price} for {order.requested_qty} contracts"
        )
        self.controller.save(bot)

    def reconcile_take_profit(self) -> None:
        """Keep exactly one native take profit matching what the bot expects.

        A fixed take profit applies once the entry has filled and only while
        trailing is off. Otherwise, or once the position is gone, any resting
        take profit is cancelled. While it applies:
          1. no live order: place one;
          2. order_updates confirmed cancellation: place again on activation;
          3. its price or size differs from the target and position: replace it.
        A triggered order leaves the stop list while its limit rests, so its
        recorded target and requested size remain authoritative until
        order_updates confirms its next exchange state.

        The filled entry, not the bot status, decides: open_deal reconciles a
        just-filled entry before it promotes the bot from pending to active.
        """
        bot = self.active_bot
        pending = next(
            (
                order
                for order in self.open_take_profit_orders()
                if str(order.order_id) == f"pending:{order.client_oid}"
            ),
            None,
        )
        if pending is not None:
            if (
                bot.trailing
                or bot.take_profit <= 0
                or pending.stop_price != bot.deal.take_profit_price
            ):
                bot.add_log(
                    f"Take profit update deferred: submitted target {pending.stop_price}, "
                    f"requested target {bot.deal.take_profit_price}; activate again after order_updates resolves the acknowledgement."
                )
                self.controller.save(bot)
            return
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
        if order.qty > 0:
            # Streaming owns reconciliation of any partial native execution.
            return
        remaining_qty = order.requested_qty - order.qty
        if abs(order.stop_price - bot.deal.take_profit_price) > self.tick_size or (
            order.requested_qty > 0 and remaining_qty != qty
        ):
            bot.add_log(
                f"Take profit parameters changed: {order.stop_price} x "
                f"{remaining_qty}, expected {bot.deal.take_profit_price} x {qty}; replacing."
            )
            self.cancel_current_sl(deal_type=DealType.take_profit)
            self.place_take_profit(qty)
