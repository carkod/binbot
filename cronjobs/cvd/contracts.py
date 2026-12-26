"""The contracts whose executions CVD collects, on the configured exchange.

KuCoin: active registered linear USDTM contracts, independent of bot fiat.
Hyperliquid: active registered perps that the exchange still lists.
"""

from dataclasses import dataclass, field
import math

from pybinbot import ExchangeId, HyperliquidFuturesPublic
from sqlalchemy import select
from sqlmodel import col

from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.symbol_catalog import HYPERLIQUID_DEXS
from api.databases.tables.cvd_table import HYPERLIQUID_SOURCE, KUCOIN_SOURCE
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable
from api.databases.utils import engine
from cronjobs.cvd.kucoin_futures import public_request


@dataclass(frozen=True)
class Universe:
    source: str
    # USDT or USDC value of one unit of size, by binbot symbol id.
    multipliers: dict[str, float]
    # The exchange's name for each id, where the feed needs it (Hyperliquid).
    names: dict[str, str] = field(default_factory=dict)


def discover_contracts(contracts: list[dict], registered: set[str]) -> dict[str, float]:
    result = {}
    for contract in contracts:
        symbol = contract.get("symbol")
        if (
            not isinstance(symbol, str)
            or symbol not in registered
            or not symbol.endswith("USDTM")
            or contract.get("status") != "Open"
            or contract.get("settleCurrency") != "USDT"
            or contract.get("isInverse") is not False
        ):
            continue
        multiplier = float(contract["multiplier"])
        if not math.isfinite(multiplier) or multiplier <= 0:
            raise ValueError("Invalid contract multiplier")
        result[symbol] = multiplier
    return result


def load_contracts() -> Universe:
    exchange_id = ExchangeId(AutotradeCrud().get_settings().exchange_id)
    if exchange_id not in (ExchangeId.KUCOIN, ExchangeId.HYPERLIQUID):
        raise NotImplementedError(
            f"CVD collection is not implemented for {exchange_id.value}"
        )
    statement = (
        select(
            col(SymbolExchangeTable.symbol_id),
            col(SymbolExchangeTable.instrument_id),
        )
        .join(
            SymbolTable,
            col(SymbolTable.id) == col(SymbolExchangeTable.symbol_id),
        )
        .where(
            col(SymbolExchangeTable.exchange_id) == exchange_id,
            col(SymbolTable.active).is_(True),
        )
    )
    if exchange_id == ExchangeId.KUCOIN:
        statement = statement.where(col(SymbolTable.id).endswith("USDTM"))
    else:
        statement = statement.where(col(SymbolTable.id).endswith("USDCM"))
    with engine.connect() as connection:
        registered = {symbol: name for symbol, name in connection.execute(statement)}

    if exchange_id == ExchangeId.KUCOIN:
        return Universe(
            KUCOIN_SOURCE,
            discover_contracts(
                public_request("/api/v1/contracts/active"), set(registered)
            ),
        )
    # A subscription to a market that Hyperliquid no longer lists is refused.
    market = HyperliquidFuturesPublic()
    listed = {
        name for dex in HYPERLIQUID_DEXS for name in market.get_asset_contexts(dex)
    }
    names = {symbol: name for symbol, name in registered.items() if name in listed}
    return Universe(HYPERLIQUID_SOURCE, dict.fromkeys(names, 1.0), names)
