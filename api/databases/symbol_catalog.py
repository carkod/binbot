from typing import Any

from pydantic import BaseModel, ConfigDict, Field, NonNegativeFloat, PositiveFloat
from pybinbot import BinanceApi, HyperliquidFutures, MarketType, QuoteAssets
from requests import get

from api.tools.config import Config, ConfigurationError


OKX_INSTRUMENTS_URL = "https://www.okx.com/api/v5/public/instruments"
CATALOG_TIMEOUT = 15
# Hyperliquid perp DEXs that binbot ingests: the main DEX ("") and the xyz
# HIP-3 DEX. A third party runs xyz (oracle, limits, halts), so its markets
# start inactive until an operator enables each one.
HYPERLIQUID_DEXS = ("", "xyz")
HIP3_INACTIVE_REASON = "HIP-3 market: enable manually"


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
    price_significant_figures: int | None = Field(default=None, ge=1)
    max_leverage: int | None = Field(default=None, ge=1)
    taker_fee_rate: float | None = Field(default=None, ge=0, lt=1)
    inactive_reason: str = Field(
        default="",
        description="Set on a symbol only when this catalog creates it; an "
        "existing symbol keeps its own state.",
    )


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


def hyperliquid_base(coin: str) -> str:
    """The base asset of a Hyperliquid coin. kPEPE counts 1000 PEPE as one
    unit, so its base is 1000PEPE. BTC is XBT, as on KuCoin."""
    if coin.startswith("k") and coin[1:].isupper():
        return f"1000{coin[1:]}"
    return "XBT" if coin == "BTC" else coin


def hyperliquid_symbol_id(name: str, quote: str) -> str:
    """Binbot id of a Hyperliquid perp: BTC -> XBTUSDCM, kPEPE ->
    1000PEPEUSDCM, xyz:TSLA -> XYZTSLAUSDCM. The DEX goes in front because
    DEXs can list the same base."""
    dex, _, coin = name.rpartition(":")
    return f"{dex.upper()}{hyperliquid_base(coin)}{quote}M"


def get_hyperliquid_catalog(fiat: str) -> list[CatalogSymbol]:
    """Live perps of the main DEX and xyz. Public data, except the taker fee
    rate, which is the account's own and stays None without its address.

    Hyperliquid perps settle in their DEX collateral (USDC for both), whatever
    the configured fiat. An xyz market whose base also trades on the main
    DEX is skipped: the main market is used, and a same-named HIP-3 market can
    be a different asset (STX is Stacks on main, Seagate on xyz).
    """
    try:
        account_address = Config().hyperliquid_account_address
    except ConfigurationError:
        account_address = ""
    client = HyperliquidFutures(account_address=account_address)
    names = {dex: list(client.get_asset_contexts(dex)) for dex in HYPERLIQUID_DEXS}
    main_bases = {hyperliquid_base(name) for name in names[""]}
    symbols = []
    for dex in HYPERLIQUID_DEXS:
        for name in names[dex]:
            coin = name.rpartition(":")[2]
            if dex and hyperliquid_base(coin) in main_bases:
                continue
            spec = client.get_contract_spec(name)
            symbols.append(
                CatalogSymbol(
                    symbol_id=hyperliquid_symbol_id(name, spec.settle_currency),
                    instrument_id=name,
                    base_asset=hyperliquid_base(coin),
                    quote_asset=spec.settle_currency,
                    tick_size=spec.tick_size,
                    lot_size=spec.lot_size,
                    min_size=spec.min_size,
                    min_notional=spec.min_notional,
                    multiplier=spec.multiplier,
                    market_type=MarketType.FUTURES,
                    price_significant_figures=spec.price_significant_figures,
                    max_leverage=spec.max_leverage,
                    taker_fee_rate=client.get_taker_fee_rate(name)
                    if account_address
                    else None,
                    inactive_reason=HIP3_INACTIVE_REASON if dex else "",
                )
            )
    return symbols
