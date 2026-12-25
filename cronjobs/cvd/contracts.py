"""Discover active registered linear USDTM contracts, independent of bot fiat."""

import math

from pybinbot import ExchangeId
from sqlalchemy import select
from sqlmodel import col

from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable
from api.databases.utils import engine
from cronjobs.cvd.kucoin_futures import public_request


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


def load_contracts() -> dict[str, float]:
    settings = AutotradeCrud().get_settings()
    if settings.exchange_id != ExchangeId.KUCOIN:
        # CVD is collected from KuCoin's trade feed only.
        raise NotImplementedError(
            f"CVD collection is not implemented for "
            f"{ExchangeId(settings.exchange_id).value}"
        )
    with engine.connect() as connection:
        registered = set(
            connection.execute(
                select(col(SymbolExchangeTable.symbol_id))
                .join(
                    SymbolTable,
                    col(SymbolTable.id) == col(SymbolExchangeTable.symbol_id),
                )
                .where(
                    col(SymbolExchangeTable.exchange_id) == ExchangeId.KUCOIN,
                    col(SymbolTable.active).is_(True),
                    col(SymbolTable.id).endswith("USDTM"),
                )
            ).scalars()
        )
    return discover_contracts(public_request("/api/v1/contracts/active"), registered)
