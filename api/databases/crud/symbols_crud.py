from time import time

from pybinbot import (
    BinbotErrors,
    ExchangeId,
    KucoinFutures,
    MarketType,
    SymbolModel,
)
from sqlmodel import select

from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.crud.symbols_crud_utils import (
    SymbolsCrudUtils,
    exchange_link,
    symbol_model,
)
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable
from api.databases.utils import get_db_session
from api.symbols.models import SymbolRequestPayload
from api.tools.config import Config


class SymbolsCrud(SymbolsCrudUtils):
    """
    Database operations for SymbolTable using short-lived sessions.
    """

    def __init__(self, exchange_id: ExchangeId | None = None):
        """`exchange_id` selects whose symbol links to read; the configured
        autotrade exchange by default."""
        super().__init__()
        self.config = Config()
        self.kucoin_futures_api = KucoinFutures(
            key=self.config.kucoin_key,
            secret=self.config.kucoin_secret,
            passphrase=self.config.kucoin_passphrase,
        )
        self.autotrade_crud = AutotradeCrud()
        self.autotrade_settings = self.autotrade_crud.get_settings()
        self.exchange_id = exchange_id or self.autotrade_settings.exchange_id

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

            link = SymbolExchangeTable(
                symbol_id=symbol,
                exchange_id=exchange_id,
                min_notional=min_notional,
                price_precision=price_precision,
                qty_precision=qty_precision,
                is_margin_trading_allowed=is_margin_trading_allowed,
                multiplier=multiplier,
            )
            session.add(link)
            session.flush()
            session.refresh(link)
            return symbol_model(symbol_table, link)

    def get_all(
        self,
        active: bool | None = None,
        market_type: MarketType | None = None,
    ) -> list[SymbolModel]:
        statement = self._exchange_combined_statement(
            self.exchange_id, market_type=market_type
        )

        if active is not None:
            statement = statement.where(SymbolTable.active == active)
            statement = statement.where(
                SymbolTable.cooldown_start_ts + (SymbolTable.cooldown * 1000)
                < (time() * 1000)
            )

        with get_db_session() as s:
            results = s.exec(statement).unique().all()

            # The statement only returns symbols linked to this exchange; take
            # that link, not one another exchange left behind.
            return [
                symbol_model(result, exchange_link(result, self.exchange_id))
                for result in results
            ]

    def get_symbol(self, symbol: str) -> SymbolModel:
        statement = self._exchange_combined_statement(self.exchange_id).where(
            SymbolTable.id == symbol
        )
        with get_db_session() as s:
            result = s.exec(statement).first()
            if result is None:
                raise BinbotErrors("Symbol not found")
            return symbol_model(result, exchange_link(result, self.exchange_id))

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

            symbol_table.active = data.active
            if data.blacklist_reason:
                symbol_table.blacklist_reason = data.blacklist_reason
            if data.cooldown:
                symbol_table.cooldown = data.cooldown
            if data.cooldown_start_ts:
                symbol_table.cooldown_start_ts = data.cooldown_start_ts
            symbol_table.futures_leverage = data.futures_leverage

            s.add(symbol_table)
            s.flush()
            s.refresh(symbol_table)

            result = SymbolModel(
                id=symbol_table.id,
                active=symbol_table.active,
                blacklist_reason=symbol_table.blacklist_reason,
                cooldown=symbol_table.cooldown,
                cooldown_start_ts=symbol_table.cooldown_start_ts,
                futures_leverage=symbol_table.futures_leverage,
                quote_asset=symbol_table.quote_asset,
                base_asset=symbol_table.base_asset,
                exchange_id=data.exchange_id,
                is_margin_trading_allowed=data.is_margin_trading_allowed,
                price_precision=data.price_precision,
                qty_precision=data.qty_precision,
                min_notional=data.min_notional,
                multiplier=data.multiplier,
            )
            return result

    def delete_symbol(self, symbol: str):
        deleted = self.get_symbol(symbol)
        with get_db_session() as s:
            statement = select(SymbolTable).where(SymbolTable.id == symbol)
            symbol_table = s.exec(statement).first()

            if not symbol_table:
                raise BinbotErrors("Symbol not found")

            s.delete(symbol_table)
            # deletion committed by get_db_session()
            return deleted
