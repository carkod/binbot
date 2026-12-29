"""A Hyperliquid that fills orders on paper.

Market data is the real public data of Hyperliquid. Orders, fills and the
position are simulated: paper_exchange_order is this exchange's order book,
so the API and streaming processes see the same orders. It holds no
credentials and inherits only the public client, so it cannot send an order.

Fill rules:
- A marketable order takes the current order book.
- A resting limit fills only when the price trades through it, not on a touch.
- A take profit with the same trigger and limit price can trigger on a touch,
  but must trade through its limit to fill.
- A stop triggers when the price reaches it. A stop-limit whose limit the
  price has already passed rests until the price trades back through it.
- When one candle reaches both a stop loss and a take profit, the stop loss
  fills first.

Resting orders are matched when the exchange is asked about them. The current
mid is checked every time. One minute candles, which show the wicks between
two checks, are read once per 15 minutes, and before any order is placed,
filled or cancelled. A candle counts only for orders that rested for all of it.
"""

from collections.abc import Callable
from time import time
from typing import Any
from uuid import uuid4

from pybinbot import (
    DealType,
    ExchangeId,
    ExchangeOrder,
    Fill,
    FuturesBalance,
    FuturesPosition,
    HyperliquidFuturesPublic,
    HyperliquidOrderRejected,
    OrderBase,
    OrderRejected,
    OrderSide,
    OrderStatus,
    Position,
    ProtectiveOrder,
    StopDirection,
    TimeInForce,
    TriggerPriceType,
)
from sqlmodel import Session, col, func, select

from api.databases.tables.paper_exchange_order_table import PaperExchangeOrderTable
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.utils import get_db_session

# Paper bots are not limited by funds.
PAPER_BALANCE = 1_000_000_000.0
# Hyperliquid's base taker rate, used when the symbol has no rate stored.
DEFAULT_TAKER_FEE_RATE = 0.00045
REPLAY_EVERY_MS = 15 * 60 * 1000
ONE_MINUTE_MS = 60 * 1000
# Hyperliquid serves the newest 5000 candles only.
MAX_REPLAY_CANDLES = 5000


class SimulatedHyperliquidFutures(HyperliquidFuturesPublic):
    def __init__(
        self,
        *,
        live_quote: Callable[[str], tuple[float, int]] | None = None,
        **kwargs: Any,
    ) -> None:
        """`live_quote` gives the current mid and when it was read, without a
        request of its own, for example from streaming's market feed."""
        super().__init__(**kwargs)
        self.live_quote = live_quote or self.ticker_quote

    def ticker_quote(self, symbol: str) -> tuple[float, int]:
        return self.get_ticker_price(symbol), int(time() * 1000)

    # ------------------------------------------------------------------
    # Account
    # ------------------------------------------------------------------
    def get_balance(self, currency: str) -> FuturesBalance:
        return FuturesBalance(
            currency=currency, available=PAPER_BALANCE, equity=PAPER_BALANCE
        )

    def set_futures_leverage(self, symbol: str, leverage: int) -> object:
        return None

    def get_position(self, symbol: str) -> FuturesPosition | None:
        with get_db_session() as session:
            self.match(session, symbol)
            quantity, entry_price, opened_at = self.net_position(session, symbol)
        if quantity == 0:
            return None
        return FuturesPosition(
            symbol=symbol,
            side=Position.long if quantity > 0 else Position.short,
            quantity=abs(quantity),
            entry_price=entry_price,
            opened_at=opened_at,
        )

    def list_positions(self, currency: str) -> list[FuturesPosition]:
        raise NotImplementedError("Paper trading does not list positions")

    def net_position(self, session: Session, symbol: str) -> tuple[float, float, int]:
        """(signed quantity, entry price, opened at) from the fills."""
        fills = session.exec(
            select(PaperExchangeOrderTable)
            .where(
                PaperExchangeOrderTable.symbol == symbol,
                col(PaperExchangeOrderTable.filled_size) > 0,
            )
            .order_by(col(PaperExchangeOrderTable.updated_at))
        ).all()
        quantity = 0.0
        entry_price = 0.0
        opened_at = 0
        for fill in fills:
            signed = (
                fill.filled_size
                if fill.side == OrderSide.buy.value
                else -fill.filled_size
            )
            total = round(quantity + signed, 10)
            if total == 0:
                entry_price, opened_at = 0.0, 0
            elif quantity == 0 or total * quantity < 0:
                entry_price, opened_at = fill.avg_price, fill.updated_at
            elif signed * quantity > 0:
                entry_price = (entry_price * quantity + fill.avg_price * signed) / total
            quantity = total
        return quantity, entry_price, opened_at

    def position_funding(
        self,
        symbol: str,
        position: Position,
        quantity: float,
        price: float,
        opened_at: int,
        closed_at: int,
    ) -> float:
        """Funding over the position's life: positive was received. A long
        pays a positive rate and a short receives it. The notional is taken at
        the entry price."""
        if quantity <= 0 or price <= 0 or closed_at <= opened_at:
            return 0.0
        direction = -1 if position == Position.short else 1
        rates = self.get_public_funding_history(symbol, opened_at, closed_at)
        return (
            -direction * quantity * price * sum(point.funding_rate for point in rates)
        )

    # ------------------------------------------------------------------
    # Orders
    # ------------------------------------------------------------------
    def place_futures_limit_order(
        self,
        *,
        symbol: str,
        side: OrderSide,
        size: float,
        leverage: int,
        price: float,
        reduce_only: bool = False,
        time_in_force: TimeInForce = TimeInForce.gtc,
        post_only: bool = False,
        client_oid: str | None = None,
    ) -> OrderBase:
        limit = self._limit_price(symbol, side, price)
        return self.place(
            symbol=symbol,
            side=side,
            size=self._format_size(symbol, size, limit, reduce_only),
            price=limit,
            order_type="limit",
            time_in_force=time_in_force.value,
            reduce_only=reduce_only,
            post_only=post_only,
            client_oid=client_oid,
        )

    def place_futures_market_order(
        self,
        *,
        symbol: str,
        side: OrderSide,
        size: float,
        leverage: int,
        client_oid: str | None = None,
    ) -> OrderBase:
        """Reduce-only market exit."""
        return self.place(
            symbol=symbol,
            side=side,
            size=self._format_size(symbol, size, self.live_quote(symbol)[0], True),
            price=0,
            order_type="market",
            time_in_force=TimeInForce.ioc.value,
            reduce_only=True,
            client_oid=client_oid,
        )

    def place_futures_stop_limit_order(
        self,
        *,
        symbol: str,
        side: OrderSide,
        size: float,
        leverage: int,
        price: float,
        stop: StopDirection,
        stop_price: float,
        stop_price_type: TriggerPriceType = TriggerPriceType.trade_price,
        client_oid: str | None = None,
    ) -> OrderBase:
        limit = self._limit_price(symbol, side, price)
        return self.place(
            symbol=symbol,
            side=side,
            size=self._format_size(symbol, size, limit, True),
            price=limit,
            order_type="limit",
            time_in_force=TimeInForce.gtc.value,
            reduce_only=True,
            client_oid=client_oid,
            trigger_price=self._format_price(symbol, stop_price),
            trigger_direction=stop,
        )

    def place_futures_stop_market_order(
        self,
        *,
        symbol: str,
        side: OrderSide,
        size: float,
        leverage: int,
        stop: StopDirection,
        stop_price: float,
        stop_price_type: TriggerPriceType = TriggerPriceType.trade_price,
        client_oid: str | None = None,
    ) -> OrderBase:
        raise NotImplementedError("Grid ladders are not paper traded")

    def place(
        self,
        *,
        symbol: str,
        side: OrderSide,
        size: float,
        price: float,
        order_type: str,
        time_in_force: str,
        reduce_only: bool,
        client_oid: str | None,
        post_only: bool = False,
        trigger_price: float = 0,
        trigger_direction: StopDirection | None = None,
    ) -> OrderBase:
        now_ms = int(time() * 1000)
        order = PaperExchangeOrderTable(
            order_id=f"paper-{uuid4().hex}",
            client_oid=self.cloid(client_oid),
            symbol=symbol,
            side=side.value,
            order_type=order_type,
            time_in_force=time_in_force,
            size=size,
            price=price,
            trigger_price=trigger_price,
            trigger_direction=trigger_direction.value if trigger_direction else None,
            reduce_only=reduce_only,
            created_at=now_ms,
            updated_at=now_ms,
            checked_at=now_ms,
        )
        with get_db_session() as session:
            try:
                # Orders already resting are settled before the new one arrives.
                self.match(session, symbol, replay=True)
                if trigger_price == 0:
                    self.take_book(session, order, post_only=post_only)
            except OrderRejected:
                raise
            except Exception as error:
                # Nothing is committed, so the order certainly does not exist.
                # A rejection lets the deal submit it again.
                raise HyperliquidOrderRejected(
                    str(error), "order", refused=True
                ) from error
            session.add(order)
            session.flush()
            return OrderBase(
                order_type=order.order_type,
                time_in_force=order.time_in_force,
                timestamp=order.created_at,
                order_id=order.order_id,
                client_oid=order.client_oid,
                requested_qty=order.size,
                stop_price=order.trigger_price,
                order_side=side.value.lower(),
                pair=symbol,
                qty=order.filled_size,
                price=order.avg_price,
                status=OrderStatus(order.status),
                deal_type=DealType.base_order,
            )

    def take_book(
        self, session: Session, order: PaperExchangeOrderTable, *, post_only: bool
    ) -> None:
        """Fill the part of a new order that crosses the current book."""
        buy = order.side == OrderSide.buy.value
        book = self.get_order_book(order.symbol)
        levels = book.asks if buy else book.bids
        at_market = order.order_type == "market"
        immediate = order.time_in_force == TimeInForce.ioc.value
        crossing = [
            (price, size)
            for price, size in levels
            if at_market or (price <= order.price if buy else price >= order.price)
        ]
        if not crossing:
            if immediate:
                order.status = OrderStatus.CANCELED.value
            return
        if post_only:
            raise HyperliquidOrderRejected(
                "Post only order would have immediately matched",
                "order",
                refused=True,
            )
        remaining = order.size
        notional = 0.0
        for price, size in crossing:
            taken = min(remaining, size)
            notional += taken * price
            remaining -= taken
            if remaining <= 0:
                break
        filled = order.size - max(remaining, 0)
        if remaining > 0 and (at_market or not immediate):
            # Beyond the visible depth: a market order pays the last level, a
            # resting limit is filled at its own price.
            notional += remaining * (crossing[-1][0] if at_market else order.price)
            filled = order.size
        self.fill(session, order, notional / filled, order.created_at, size=filled)
        if filled < order.size and immediate:
            order.status = OrderStatus.CANCELED.value

    def fill(
        self,
        session: Session,
        order: PaperExchangeOrderTable,
        price: float,
        at_ms: int,
        *,
        size: float | None = None,
    ) -> None:
        size = order.size if size is None else size
        if order.reduce_only:
            quantity, _, _ = self.net_position(session, order.symbol)
            closable = -quantity if order.side == OrderSide.buy.value else quantity
            size = min(size, max(closable, 0))
        order.updated_at = at_ms
        if size <= 0:
            # Nothing left to reduce, as Hyperliquid cancels such an order.
            order.status = OrderStatus.CANCELED.value
            return
        order.filled_size = size
        order.avg_price = price
        order.fee = size * price * self.taker_fee_rate(session, order.symbol)
        order.status = OrderStatus.FILLED.value
        session.add(order)
        session.flush()

    def taker_fee_rate(self, session: Session, symbol: str) -> float:
        rate = session.exec(
            select(SymbolExchangeTable.taker_fee_rate).where(
                SymbolExchangeTable.exchange_id == ExchangeId.HYPERLIQUID,
                func.coalesce(
                    SymbolExchangeTable.instrument_id, SymbolExchangeTable.symbol_id
                )
                == symbol,
            )
        ).first()
        return DEFAULT_TAKER_FEE_RATE if rate is None else rate

    # ------------------------------------------------------------------
    # Matching
    # ------------------------------------------------------------------
    def match(self, session: Session, symbol: str, *, replay: bool = False) -> None:
        """Fill the resting orders of `symbol` that the price has reached."""
        orders = list(
            session.exec(
                select(PaperExchangeOrderTable)
                .where(
                    PaperExchangeOrderTable.symbol == symbol,
                    PaperExchangeOrderTable.status == OrderStatus.NEW.value,
                )
                .order_by(col(PaperExchangeOrderTable.created_at))
                .with_for_update()
            ).all()
        )
        if not orders:
            return
        # A stop loss is matched before anything else in the same candle.
        orders.sort(key=self.match_priority)
        now_ms = int(time() * 1000)
        mid, quoted_at = self.live_quote(symbol)
        cursor = min(order.checked_at for order in orders)
        if (
            replay
            or now_ms // REPLAY_EVERY_MS > cursor // REPLAY_EVERY_MS
            or any(self.reached(order, high=mid, low=mid) for order in orders)
        ):
            self.replay_candles(session, symbol, orders, cursor, now_ms)
        for order in orders:
            # A quote read before an order existed says nothing about it.
            if order.status == OrderStatus.NEW.value and order.created_at <= quoted_at:
                self.observe(session, order, mid, mid, mid, now_ms)
            session.add(order)

    def replay_candles(
        self,
        session: Session,
        symbol: str,
        orders: list[PaperExchangeOrderTable],
        cursor: int,
        now_ms: int,
    ) -> None:
        if now_ms // ONE_MINUTE_MS == cursor // ONE_MINUTE_MS:
            return
        candles = self.get_ui_klines(
            symbol=symbol,
            interval="1min",
            limit=min((now_ms - cursor) // ONE_MINUTE_MS + 2, MAX_REPLAY_CANDLES),
            start_time=cursor,
            end_time=now_ms,
        )
        for candle in candles:
            open_time, open_price, high, low, close_time = (
                int(candle[0]),
                candle[1],
                candle[2],
                candle[3],
                int(candle[6]),
            )
            if close_time >= now_ms:
                break
            for order in orders:
                if order.status != OrderStatus.NEW.value:
                    continue
                if order.checked_at <= open_time:
                    self.observe(session, order, open_price, high, low, close_time)
                order.checked_at = max(order.checked_at, close_time + 1)

    @staticmethod
    def match_priority(order: PaperExchangeOrderTable) -> int:
        if order.trigger_direction is None:
            return 2
        closes_long = order.side == OrderSide.sell.value
        falling = order.trigger_direction == StopDirection.down.value
        return 0 if closes_long == falling else 1

    @staticmethod
    def reached(order: PaperExchangeOrderTable, *, high: float, low: float) -> bool:
        """The price range triggers or fills the order."""
        if order.trigger_price > 0 and not order.triggered:
            if order.trigger_direction == StopDirection.down.value:
                return low <= order.trigger_price
            return high >= order.trigger_price
        if order.side == OrderSide.buy.value:
            return low < order.price
        return high > order.price

    def observe(
        self,
        session: Session,
        order: PaperExchangeOrderTable,
        open_price: float,
        high: float,
        low: float,
        at_ms: int,
    ) -> None:
        """Apply one price range to a resting order."""
        if not self.reached(order, high=high, low=low):
            return
        if order.trigger_price == 0 or order.triggered:
            self.fill(session, order, order.price, at_ms)
            return
        order.triggered = True
        order.updated_at = at_ms
        if (
            order.price == order.trigger_price
            and self.match_priority(order) == 1
            and not self.reached(order, high=high, low=low)
        ):
            # Keep this minute eligible for replay. A trade through this limit
            # also satisfies the trigger, so the candle cannot fill it too early.
            return
        # For other conditional orders, prices before the trigger cannot fill
        # the resting limit.
        order.checked_at = max(order.checked_at, at_ms)
        # A range that opens beyond the trigger gapped past it.
        if order.trigger_direction == StopDirection.down.value:
            price = min(open_price, order.trigger_price)
            opened_triggered = open_price <= order.trigger_price
        else:
            price = max(open_price, order.trigger_price)
            opened_triggered = open_price >= order.trigger_price
        if order.price == 0 or (
            price <= order.price
            if order.side == OrderSide.buy.value
            else price >= order.price
        ):
            self.fill(session, order, price, at_ms)
        elif opened_triggered and self.reached(order, high=high, low=low):
            # The stop fired at the open, so the rest of the range came after
            # it and traded back through the limit.
            self.fill(session, order, order.price, at_ms)

    # ------------------------------------------------------------------
    # Order state
    # ------------------------------------------------------------------
    @staticmethod
    def cloid(client_oid: str | None) -> str:
        """Client ids read back as Hyperliquid writes them: 0x and hex."""
        value = client_oid or uuid4().hex
        return f"0x{value.lower().removeprefix('0x').replace('-', '')}"

    def find(
        self,
        session: Session,
        symbol: str,
        order_id: str | None = None,
        client_oid: str | None = None,
    ) -> PaperExchangeOrderTable | None:
        if order_id is None and client_oid is None:
            raise ValueError("order_id or client_oid is required")
        statement = select(PaperExchangeOrderTable).where(
            PaperExchangeOrderTable.symbol == symbol
        )
        if order_id is not None:
            statement = statement.where(PaperExchangeOrderTable.order_id == order_id)
        else:
            statement = statement.where(
                PaperExchangeOrderTable.client_oid == self.cloid(client_oid)
            )
        return session.exec(statement).first()

    def get_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_oid: str | None = None,
    ) -> ExchangeOrder | None:
        with get_db_session() as session:
            self.match(session, symbol)
            row = self.find(session, symbol, order_id, client_oid)
            if row is None:
                return None
            status = OrderStatus(row.status)
            conditional = row.trigger_price > 0
            return ExchangeOrder(
                order_id=row.order_id,
                client_oid=row.client_oid,
                symbol=row.symbol,
                side=OrderSide(row.side),
                order_type=row.order_type,
                status=status,
                size=row.size,
                filled_size=row.filled_size,
                avg_price=row.avg_price,
                price=row.price,
                reduce_only=row.reduce_only,
                time_in_force=row.time_in_force,
                is_conditional=conditional,
                trigger_price=row.trigger_price,
                created_at=row.created_at,
                updated_at=row.updated_at,
                exchange_status=status.value,
                is_active=status == OrderStatus.NEW,
                triggered=row.triggered if conditional else None,
                cancel_requested=status == OrderStatus.CANCELED,
                closed_at=None if status == OrderStatus.NEW else row.updated_at,
            )

    def get_order_execution(
        self, order_id: str, symbol: str
    ) -> tuple[float, float, int]:
        with get_db_session() as session:
            self.match(session, symbol)
            row = self.find(session, symbol, order_id)
            if row is None or row.filled_size <= 0:
                return 0.0, 0.0, 0
            return row.filled_size, row.avg_price, row.updated_at

    def list_fills(
        self,
        symbol: str,
        order_id: str | None = None,
        *,
        start_at: int | None = None,
        end_at: int | None = None,
    ) -> list[Fill]:
        statement = select(PaperExchangeOrderTable).where(
            PaperExchangeOrderTable.symbol == symbol,
            col(PaperExchangeOrderTable.filled_size) > 0,
        )
        if order_id is not None:
            statement = statement.where(PaperExchangeOrderTable.order_id == order_id)
        if start_at is not None:
            statement = statement.where(PaperExchangeOrderTable.updated_at >= start_at)
        if end_at is not None:
            statement = statement.where(PaperExchangeOrderTable.updated_at <= end_at)
        with get_db_session() as session:
            self.match(session, symbol)
            return [
                Fill(
                    order_id=row.order_id,
                    trade_id=row.id.hex,
                    symbol=row.symbol,
                    side=OrderSide(row.side),
                    size=row.filled_size,
                    price=row.avg_price,
                    fee=row.fee,
                    time=row.updated_at,
                    order_type=row.order_type,
                )
                for row in session.exec(statement).all()
            ]

    def list_protective_orders(self, symbol: str) -> list[ProtectiveOrder]:
        with get_db_session() as session:
            self.match(session, symbol)
            rows = session.exec(
                select(PaperExchangeOrderTable).where(
                    PaperExchangeOrderTable.symbol == symbol,
                    PaperExchangeOrderTable.status == OrderStatus.NEW.value,
                    col(PaperExchangeOrderTable.trigger_price) > 0,
                    col(PaperExchangeOrderTable.triggered).is_(False),
                )
            ).all()
            return [
                ProtectiveOrder(
                    order_id=row.order_id,
                    client_oid=row.client_oid,
                    symbol=row.symbol,
                    side=OrderSide(row.side),
                    size=row.size,
                    trigger_price=row.trigger_price,
                    trigger_direction=StopDirection(row.trigger_direction),
                    limit_price=row.price or None,
                    reduce_only=row.reduce_only,
                    created_at=row.created_at,
                )
                for row in rows
            ]

    def cancel_order(self, symbol: str, order_id: str) -> bool:
        with get_db_session() as session:
            # A fill that happened before the cancel wins.
            self.match(session, symbol, replay=True)
            row = self.find(session, symbol, order_id)
            if row is None or row.status != OrderStatus.NEW.value:
                return False
            row.status = OrderStatus.CANCELED.value
            row.updated_at = int(time() * 1000)
            session.add(row)
            return True

    def cancel_protective_orders(self, symbol: str, order_ids: list[str]) -> list[str]:
        return [
            order_id for order_id in order_ids if self.cancel_order(symbol, order_id)
        ]

    def cancel_all_futures_orders(self, symbol: str) -> list[str]:
        raise NotImplementedError("Grid ladders are not paper traded")
