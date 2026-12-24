from time import time

from pybinbot import (
    BinbotErrors,
    ExchangeId,
    KucoinApi,
    KucoinFutures,
    MarketType,
    SymbolModel,
)
from sqlmodel import select

from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.crud.symbols_crud_utils import SymbolsCrudUtils
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable
from api.databases.utils import get_db_session
from api.symbols.models import SymbolRequestPayload
from api.tools.config import Config


def symbol_model(symbol: SymbolTable, link: SymbolExchangeTable) -> SymbolModel:
    """The symbol as one exchange sees it.

    `active` is false when an operator blacklisted the symbol for every
    exchange, or when this exchange does not list it for trading. The operator
    reason comes first; the exchange's reason shows otherwise.
    """
    exchange_restricted = symbol.active and bool(link.listing_reason)
    return SymbolModel(
        id=symbol.id,
        active=symbol.active and not link.listing_reason,
        blacklist_reason=(
            link.listing_reason if exchange_restricted else symbol.blacklist_reason
        ),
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
    )


class SymbolsCrud(SymbolsCrudUtils):
    """
    Database operations for SymbolTable using short-lived sessions.
    """

    def __init__(self):
        super().__init__()
        self.config = Config()
        self.kucoin_api = KucoinApi(
            key=self.config.kucoin_key,
            secret=self.config.kucoin_secret,
            passphrase=self.config.kucoin_passphrase,
        )
        self.kucoin_futures_api = KucoinFutures(
            key=self.config.kucoin_key,
            secret=self.config.kucoin_secret,
            passphrase=self.config.kucoin_passphrase,
        )
        self.autotrade_crud = AutotradeCrud()
        self.autotrade_settings = self.autotrade_crud.get_settings()
        self.exchange_id = self.autotrade_settings.exchange_id

    @staticmethod
    def get_price_precision(
        symbol_row: SymbolTable,
        exchange_id: ExchangeId,
    ) -> int | None:
        """Return the requested exchange precision, falling back to the first."""
        exchange_values = symbol_row.exchange_values or []
        for exchange_value in exchange_values:
            if exchange_value.exchange_id == exchange_id:
                return exchange_value.price_precision
        if exchange_values:
            return exchange_values[0].price_precision
        return None

    def add_symbol(
        self,
        symbol: str,
        quote_asset: str,
        base_asset: str,
        exchange_id: ExchangeId,
        active: bool = True,
        reason: str | None = "",
        price_precision: int = 0,
        qty_precision: int = 0,
        min_notional: float = 0,
        cooldown: int = 0,
        cooldown_start_ts: int = 0,
        futures_leverage: int = 1,
        is_margin_trading_allowed: bool = False,
        multiplier: float = 1.0,
    ) -> SymbolModel:
        # use a fresh session to avoid blockers from long-live transactions
        with get_db_session() as session:
            symbol_table = SymbolTable(
                id=symbol,
                blacklist_reason=reason or "",
                active=active,
                cooldown=cooldown,
                cooldown_start_ts=cooldown_start_ts,
                futures_leverage=futures_leverage,
                quote_asset=quote_asset,
                base_asset=base_asset,
            )
            session.add(symbol_table)
            session.flush()
            session.refresh(symbol_table)

            exchange_link = SymbolExchangeTable(
                symbol_id=symbol,
                exchange_id=exchange_id,
                min_notional=min_notional,
                price_precision=price_precision,
                qty_precision=qty_precision,
                is_margin_trading_allowed=is_margin_trading_allowed,
                multiplier=multiplier,
            )
            session.add(exchange_link)
            session.flush()
            session.refresh(exchange_link)
            return symbol_model(symbol_table, exchange_link)

    def get_all(
        self,
        active: bool | None = None,
        market_type: MarketType | None = None,
    ) -> list[SymbolModel]:
        statement = self._exchange_combined_statement(
            self.exchange_id, market_type=market_type
        )

        if active is not None:
            statement = statement.where(
                SymbolTable.cooldown_start_ts + (SymbolTable.cooldown * 1000)
                < (time() * 1000)
            )

        with get_db_session() as s:
            results = s.exec(statement).unique().all()
            # The statement only returns symbols linked to this exchange; take
            # that link, not one another exchange holds for the same symbol.
            symbols = [
                symbol_model(
                    result,
                    next(
                        ev
                        for ev in result.exchange_values
                        if ev.exchange_id == self.exchange_id
                    ),
                )
                for result in results
            ]
        if active is None:
            return symbols
        return [symbol for symbol in symbols if symbol.active == active]

    def get_symbol(self, symbol: str) -> SymbolModel:
        statement = self._exchange_combined_statement(self.exchange_id).where(
            SymbolTable.id == symbol
        )
        with get_db_session() as s:
            result = s.exec(statement).first()
            if result:
                exchange_values = result.exchange_values or []
                if not exchange_values:
                    raise BinbotErrors(
                        "No exchange values found for symbol and exchange"
                    )
                for exchange_value in exchange_values:
                    if exchange_value.exchange_id == self.exchange_id:
                        ev = exchange_value
                        break
                else:
                    ev = exchange_values[0]

                return symbol_model(result, ev)
            else:
                raise BinbotErrors("Symbol not found")

    def start_cooldown(self, symbol: str, cooldown_seconds: int) -> None:
        with get_db_session() as session:
            symbol_table = session.get(SymbolTable, symbol)
            if symbol_table is None:
                raise BinbotErrors("Symbol not found")

            now_ms = int(time() * 1000)
            symbol_table.cooldown = max(int(cooldown_seconds), 0)
            symbol_table.cooldown_start_ts = now_ms
            symbol_table.updated_at = now_ms
            session.add(symbol_table)

    def edit_symbol_item(self, data: SymbolRequestPayload) -> SymbolModel:
        with get_db_session() as s:
            statement = select(SymbolTable).where(SymbolTable.id == data.symbol)
            symbol_table = s.exec(statement).first()

            if not symbol_table:
                raise BinbotErrors("Symbol not found")

            link = next(
                (
                    ev
                    for ev in symbol_table.exchange_values
                    if ev.exchange_id == data.exchange_id
                ),
                None,
            )
            if link is None:
                raise BinbotErrors("Symbol is not listed on this exchange")
            # The terminal sends back the state it showed. An exchange's listing
            # reason is not an operator blacklist, so it never becomes global.
            echoes_listing = (
                bool(link.listing_reason)
                and data.blacklist_reason == link.listing_reason
            )
            if data.active or not echoes_listing:
                symbol_table.active = data.active
            if data.blacklist_reason and not echoes_listing:
                symbol_table.blacklist_reason = data.blacklist_reason
            if data.cooldown:
                symbol_table.cooldown = data.cooldown
            if data.cooldown_start_ts:
                symbol_table.cooldown_start_ts = data.cooldown_start_ts
            symbol_table.futures_leverage = data.futures_leverage

            s.add(symbol_table)
            s.flush()
            s.refresh(symbol_table)
            return symbol_model(symbol_table, link)

    def delete_symbol(self, symbol: str):
        symbol_model = self.get_symbol(symbol)
        with get_db_session() as s:
            statement = select(SymbolTable).where(SymbolTable.id == symbol)
            symbol_table = s.exec(statement).first()

            if not symbol_table:
                raise BinbotErrors("Symbol not found")

            s.delete(symbol_table)
            # deletion committed by get_db_session()
            return symbol_model
