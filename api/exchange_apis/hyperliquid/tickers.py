"""24h tickers of the Hyperliquid perps that binbot can trade."""

from dataclasses import dataclass

from pybinbot import ExchangeId, HyperliquidFuturesPublic
from sqlmodel import Session, col, select

from api.databases.symbol_catalog import HYPERLIQUID_DEXS
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable


@dataclass(frozen=True)
class HyperliquidTicker:
    """One market, with the field names of a KuCoin contract, so breadth and
    mover code reads both exchanges the same way."""

    symbol: str
    settle_currency: str
    last_trade_price: float
    price_chg_pct: float
    turnover_of24h: float
    status: str = "Open"
    is_inverse: bool = False


def hyperliquid_tickers(session: Session) -> list[HyperliquidTicker]:
    """Every active Hyperliquid symbol with a price and 24h volume.

    Inactive symbols are left out: HIP-3 markets stay off until enabled, and
    would otherwise take the top places of a ranking nobody can trade.
    """
    listed = {
        name: (symbol_id, quote_asset)
        for name, symbol_id, quote_asset in session.exec(
            select(
                SymbolExchangeTable.instrument_id,
                SymbolTable.id,
                SymbolTable.quote_asset,
            )
            .join(
                SymbolTable,
                col(SymbolExchangeTable.symbol_id) == col(SymbolTable.id),
            )
            .where(
                SymbolExchangeTable.exchange_id == ExchangeId.HYPERLIQUID,
                col(SymbolTable.active).is_(True),
            )
        ).all()
    }
    market = HyperliquidFuturesPublic()
    tickers = []
    for dex in HYPERLIQUID_DEXS:
        for name, context in market.get_asset_contexts(dex).items():
            price = float(context.get("markPx") or 0)
            reference = float(context.get("prevDayPx") or 0)
            turnover = float(context.get("dayNtlVlm") or 0)
            if name not in listed or min(price, reference, turnover) <= 0:
                continue
            symbol_id, quote_asset = listed[name]
            tickers.append(
                HyperliquidTicker(
                    symbol=symbol_id,
                    settle_currency=quote_asset,
                    last_trade_price=price,
                    price_chg_pct=price / reference - 1,
                    turnover_of24h=turnover,
                )
            )
    return tickers
