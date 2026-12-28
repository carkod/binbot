from typing import Optional, cast
from sqlalchemy import exists
from sqlalchemy.orm import selectinload, QueryableAttribute
from sqlalchemy.sql.expression import ColumnElement
from sqlmodel import select, Session
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable
from api.databases.utils import get_db_session
from pybinbot import BinbotErrors, ExchangeId, MarketType, SymbolModel


def symbol_model(symbol: SymbolTable, link: SymbolExchangeTable) -> SymbolModel:
    """The symbol as one exchange sees it: the shared symbol row joined with
    that exchange's link. `symbol` is the exchange's own name for the pair
    (`instrument_id`), or the symbol id when the link has none."""
    return SymbolModel(
        id=symbol.id,
        symbol=link.instrument_id or symbol.id,
        active=symbol.active,
        blacklist_reason=symbol.blacklist_reason,
        cooldown=symbol.cooldown,
        cooldown_start_ts=symbol.cooldown_start_ts,
        futures_leverage=symbol.futures_leverage,
        quote_asset=symbol.quote_asset,
        base_asset=symbol.base_asset,
        exchange_id=link.exchange_id,
        is_margin_trading_allowed=link.is_margin_trading_allowed,
        price_precision=link.price_precision,
        qty_precision=link.qty_precision,
        min_notional=link.min_notional,
        multiplier=link.multiplier,
        tick_size=link.tick_size,
        lot_size=link.lot_size,
        price_significant_figures=link.price_significant_figures,
        max_leverage=link.max_leverage,
        taker_fee_rate=link.taker_fee_rate,
    )


def exchange_link(symbol: SymbolTable, exchange_id: ExchangeId) -> SymbolExchangeTable:
    """The symbol's link for one exchange. Another exchange's link never
    stands in for it: its names, steps and limits would be wrong."""
    for link in symbol.exchange_values or []:
        if link.exchange_id == exchange_id:
            return link
    raise BinbotErrors(f"Symbol {symbol.id} is not listed on {exchange_id}")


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

        if exchange_id == ExchangeId.HYPERLIQUID:
            # Every Hyperliquid link is a perpetual; there is no spot or margin.
            if market_type not in (None, MarketType.FUTURES):
                raise NotImplementedError(
                    f"Hyperliquid has no {market_type} market type in binbot"
                )
            return statement

        if market_type == MarketType.FUTURES and exchange_id != ExchangeId.KUCOIN:
            raise NotImplementedError(
                "Futures market type is only supported for Kucoin and Hyperliquid"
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
        instrument_id: str | None = None,
        min_size: float | None = None,
        price_significant_figures: int | None = None,
        max_leverage: int | None = None,
        taker_fee_rate: float | None = None,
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
        not be powers of ten); `None` leaves stored values alone. The same holds
        for `price_significant_figures` (Hyperliquid's price rule),
        `max_leverage` and `taker_fee_rate`.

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
            link = SymbolExchangeTable(
                symbol_id=symbol,
                exchange_id=exchange_id,
                min_notional=min_notional,
                price_precision=price_precision,
                qty_precision=qty_precision,
                is_margin_trading_allowed=bool(is_margin_trading_allowed),
                multiplier=1.0 if multiplier is None else multiplier,
                tick_size=tick_size,
                lot_size=lot_size,
                instrument_id=instrument_id,
                min_size=min_size,
                price_significant_figures=price_significant_figures,
                max_leverage=max_leverage,
                taker_fee_rate=taker_fee_rate,
            )
            session.add(link)
            # commit/refresh handled by get_db_session() caller
            session.flush()
            session.refresh(link)
            return link

        refreshed: dict[str, int | float | bool | str] = {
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
        if instrument_id is not None:
            refreshed["instrument_id"] = instrument_id
        if min_size is not None:
            refreshed["min_size"] = min_size
        if price_significant_figures is not None:
            refreshed["price_significant_figures"] = price_significant_figures
        if max_leverage is not None:
            refreshed["max_leverage"] = max_leverage
        if taker_fee_rate is not None:
            refreshed["taker_fee_rate"] = taker_fee_rate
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

    def base_asset(self, symbol: str) -> Optional[str]:
        query = select(SymbolTable.base_asset).where(SymbolTable.id == symbol)
        with get_db_session() as s:
            base_asset = s.exec(query).first()
            return base_asset
