from typing import Optional, cast
from sqlalchemy import exists
from sqlalchemy.orm import selectinload, QueryableAttribute
from sqlalchemy.sql.expression import ColumnElement
from sqlmodel import select, Session
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable
from api.databases.utils import get_db_session
from pybinbot import ExchangeId, MarketType, decimal_places


class SymbolsCrudUtils:
    # -------------------------
    # Utility helpers
    # -------------------------
    def _exchange_combined_statement(
        self, exchange_id: ExchangeId, market_type: MarketType | None = None
    ):
        exchange_exists = exists().where(
            cast(ColumnElement, SymbolExchangeTable.exchange_id == exchange_id)
            & cast(ColumnElement, SymbolExchangeTable.symbol_id == SymbolTable.id)
        )

        statement = (
            select(SymbolTable)
            .options(
                selectinload(cast(QueryableAttribute, SymbolTable.exchange_values)),
            )
            .where(exchange_exists)
        )

        if market_type == MarketType.FUTURES and exchange_id != ExchangeId.KUCOIN:
            raise NotImplementedError(
                "Futures market type is only supported for Kucoin exchange"
            )

        if exchange_id == ExchangeId.KUCOIN and market_type == MarketType.FUTURES:
            statement = statement.where(SymbolTable.id.endswith("USDTM"))

        return statement

    # -------------------------
    # Insert / update helpers (explicit session)
    # -------------------------
    def upsert_exchange_link(
        self,
        session: Session,
        symbol: str,
        exchange_id: ExchangeId,
        min_notional: float,
        price_precision: int,
        qty_precision: int,
        is_margin_trading_allowed: bool | None,
        multiplier: float | None = None,
        tick_size: float | None = None,
        lot_size: float | None = None,
    ):
        """
        Creates the exchange link, or refreshes an existing one from the exchange.

        Re-ingestion is the source of truth for what the exchange accepts, so
        `price_precision` and `qty_precision` are refreshed on every run:
        KuCoin narrows tick sizes over time, and a stale precision rounds prices
        onto a coarser grid than the exchange allows.

        `multiplier` and `is_margin_trading_allowed` accept `None` when the
        caller has no value to report: spot and margin ingestion report no
        contract multiplier, and futures ingestion reports no margin flag. A
        `None` leaves the stored value alone, so one pass never resets what the
        other pass owns when both cover the same symbol (any fiat but USDT).

        `tick_size` and `lot_size` are the exchange's exact increments (they need
        not be powers of ten); `None` leaves stored values alone.

        `min_notional` is refreshed too: spot reports KuCoin's `minFunds`, and
        futures report 0 because their minimum order is one lot.
        """
        existing_exchange_link = session.exec(
            select(SymbolExchangeTable).where(
                (SymbolExchangeTable.symbol_id == symbol)
                & (SymbolExchangeTable.exchange_id == exchange_id)
            )
        ).first()
        if not existing_exchange_link:
            exchange_link = SymbolExchangeTable(
                symbol_id=symbol,
                exchange_id=exchange_id,
                min_notional=min_notional,
                price_precision=price_precision,
                qty_precision=qty_precision,
                is_margin_trading_allowed=bool(is_margin_trading_allowed),
                multiplier=1.0 if multiplier is None else multiplier,
                tick_size=tick_size,
                lot_size=lot_size,
            )
            session.add(exchange_link)
            # commit/refresh handled by get_db_session() caller
            session.flush()
            session.refresh(exchange_link)
            return exchange_link

        refreshed: dict[str, int | float | bool] = {
            "price_precision": price_precision,
            "qty_precision": qty_precision,
            "min_notional": min_notional,
        }
        if multiplier is not None:
            refreshed["multiplier"] = multiplier
        if is_margin_trading_allowed is not None:
            refreshed["is_margin_trading_allowed"] = is_margin_trading_allowed
        if tick_size is not None:
            refreshed["tick_size"] = tick_size
        if lot_size is not None:
            refreshed["lot_size"] = lot_size
        changed = {
            field: value
            for field, value in refreshed.items()
            if getattr(existing_exchange_link, field) != value
        }
        if changed:
            for field, value in changed.items():
                setattr(existing_exchange_link, field, value)
            session.add(existing_exchange_link)
            session.flush()
            session.refresh(existing_exchange_link)
        return existing_exchange_link

    def calculate_precisions(self, item) -> tuple[int, int, float]:
        price_precision = 0
        qty_precision = 0
        min_notional: float = 0

        for filter in item["filters"]:
            if filter["filterType"] == "PRICE_FILTER":
                price_precision = decimal_places(filter["tickSize"])

            if filter["filterType"] == "LOT_SIZE":
                qty_precision = decimal_places(filter["stepSize"])

            if filter["filterType"] == "NOTIONAL":
                min_notional = float(filter["minNotional"])

        return price_precision, qty_precision, min_notional

    def base_asset(self, symbol: str) -> Optional[str]:
        query = select(SymbolTable.base_asset).where(SymbolTable.id == symbol)
        with get_db_session() as s:
            base_asset = s.exec(query).first()
            return base_asset
