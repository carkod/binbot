from typing import Any

from pydantic import BaseModel, ConfigDict, Field, NonNegativeFloat, PositiveFloat
from pybinbot import BinanceApi, MarketType, QuoteAssets
from requests import get


OKX_INSTRUMENTS_URL = "https://www.okx.com/api/v5/public/instruments"
CATALOG_TIMEOUT = 15


class CatalogSymbol(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    symbol_id: str = Field(min_length=1)
    instrument_id: str = Field(min_length=1)
    base_asset: str = Field(min_length=1)
    quote_asset: str = Field(min_length=1)
    tick_size: PositiveFloat
    lot_size: PositiveFloat
    min_size: PositiveFloat
    min_notional: NonNegativeFloat = 0.0
    multiplier: PositiveFloat = 1.0
    is_margin_trading_allowed: bool = False
    market_type: MarketType = MarketType.SPOT


def catalog_rows(payload: Any, key: str) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        raise ValueError("Expected a symbol catalog object")
    rows = payload.get(key)
    if (
        not isinstance(rows, list)
        or not rows
        or not all(isinstance(row, dict) for row in rows)
    ):
        raise ValueError(f"Missing or invalid symbol catalog: {key}")
    return rows


def get_binance_catalog(fiat: str) -> list[CatalogSymbol]:
    api = BinanceApi(key="", secret="")
    payload = api.request(url=api.exchangeinfo_url, timeout=CATALOG_TIMEOUT)
    symbols = []
    for row in catalog_rows(payload, "symbols"):
        if row["quoteAsset"] != fiat or fiat == "TRY" or fiat not in QuoteAssets:
            continue
        symbol = row["symbol"]
        if row["status"] != "TRADING" or symbol.startswith(
            ("DOWN", "UP", "AUD", "USDT", "EUR", "GBP")
        ):
            continue
        filters = {item["filterType"]: item for item in row["filters"]}
        notional = filters.get("NOTIONAL") or filters.get("MIN_NOTIONAL", {})
        lot = filters["LOT_SIZE"]
        symbols.append(
            CatalogSymbol(
                symbol_id=symbol,
                instrument_id=symbol,
                base_asset=row["baseAsset"],
                quote_asset=fiat,
                tick_size=filters["PRICE_FILTER"]["tickSize"],
                lot_size=lot["stepSize"],
                min_size=lot["minQty"],
                min_notional=notional.get("minNotional", 0),
                is_margin_trading_allowed=row.get("isMarginTradingAllowed", False),
            )
        )
    return symbols


def get_okx_catalog(fiat: str) -> list[CatalogSymbol]:
    symbols = []
    for market in ("SPOT", "SWAP"):
        response = get(
            OKX_INSTRUMENTS_URL, params={"instType": market}, timeout=CATALOG_TIMEOUT
        )
        response.raise_for_status()
        payload = response.json()
        rows = catalog_rows(payload, "data")
        if payload.get("code") != "0":
            raise ValueError(
                f"OKX rejected the {market} catalog request: {payload.get('code')}"
            )

        for row in rows:
            if row["state"] != "live" or row.get("ruleType", "normal") != "normal":
                continue
            instrument_id = row["instId"]
            if market == "SPOT":
                base, quote = row["baseCcy"], row["quoteCcy"]
                if quote != fiat or quote not in QuoteAssets:
                    continue
                symbol = f"{base}{quote}"
                multiplier = 1.0
                market_type = MarketType.SPOT
            else:
                if row["ctType"] != "linear" or row["settleCcy"] != "USDT":
                    continue
                base, quote = row["instFamily"].rsplit("-", 1)
                if quote != "USDT" or row["ctValCcy"] != base:
                    continue
                # KuCoin already registers the BTC perpetual under XBTUSDTM.
                symbol = f"{'XBT' if base == 'BTC' else base}{quote}M"
                multiplier = float(row["ctVal"])
                market_type = MarketType.FUTURES

            symbols.append(
                CatalogSymbol(
                    symbol_id=symbol,
                    instrument_id=instrument_id,
                    base_asset=base,
                    quote_asset=quote,
                    tick_size=row["tickSz"],
                    lot_size=row["lotSz"],
                    min_size=row["minSz"],
                    multiplier=multiplier,
                    market_type=market_type,
                )
            )
    return symbols
