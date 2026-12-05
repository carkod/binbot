import logging
from typing import cast

from sqlalchemy import ColumnElement, text
from sqlmodel import select
from api.databases.crud.symbols_crud import SymbolsCrud
from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.tables.symbol_table import SymbolTable
from api.databases.utils import get_db_session
from pybinbot import QuoteAssets, ExchangeId
from kucoin_universal_sdk.generate.spot.market.model_get_all_symbols_resp import (
    GetAllSymbolsResp,
)
from kucoin_universal_sdk.generate.futures.market.model_get_all_symbols_resp import (
    GetAllSymbolsResp as FuturesGetAllSymbolsResp,
)

FUTURES_SUFFIX = "USDTM"
DELISTED_FUTURES_REASON = "Delisted from KuCoin futures"
# A listing below half of the active stored contracts is treated as a fault.
MIN_TRUSTED_LISTING_RATIO = 0.5


class SymbolDataEtl(SymbolsCrud):
    """
    Exchange data manipulation to ingest symbols
    data into the database before CRUD operations.
    """

    def __init__(self):
        super().__init__()
        self.autotrade_settings = AutotradeCrud().get_settings()
        self.fiat = self.autotrade_settings.fiat

    def binance_symbols_ingestion(self):
        exchange_info_data = self.binance_api.exchange_info()
        filtered_symbols = [
            item
            for item in exchange_info_data["symbols"]
            if str(item["symbol"]).endswith(self.fiat)
        ]

        for item in filtered_symbols:
            if item["status"] != "TRADING" or item["symbol"].startswith(
                ("DOWN", "UP", "AUD", "USDT", "EUR", "GBP")
            ):
                continue
            if item["quoteAsset"] == "TRY":
                continue
            if item["quoteAsset"] in list(QuoteAssets):
                price_precision, qty_precision, min_notional = (
                    self.calculate_precisions(item)
                )
                self.add_symbol(
                    symbol=item["symbol"],
                    quote_asset=item["quoteAsset"],
                    base_asset=item["baseAsset"],
                    exchange_id=ExchangeId.BINANCE,
                    active=True,
                    price_precision=price_precision,
                    qty_precision=qty_precision,
                    min_notional=min_notional,
                    is_margin_trading_allowed=item.get("isMarginTradingAllowed", False),
                )

    def ingest_futures_data(self, all_raw_symbols: FuturesGetAllSymbolsResp):
        """
        - Ingest futures data as a data seed (empty local database)
        - Reingests through cronjob
        - Resets data (when delete_existing=True)
        - Deactivates contracts KuCoin no longer lists, and reactivates them
          if they return
        """
        futures_suffix = f"{self.fiat}M" if self.fiat == "USDT" else self.fiat
        listed: set[str] = set()
        for item in all_raw_symbols.data:
            symbol = item.symbol

            if futures_suffix and not symbol.endswith(futures_suffix):
                continue
            listed.add(symbol)

            active = True
            if symbol.startswith(("BTC", "ETH")):
                active = False

            if item.quote_currency in list(QuoteAssets):
                price_precision = self._convert_to_int(item.tick_size)
                qty_precision = self._convert_to_int(item.lot_size)
                multiplier = float(item.multiplier)
                min_notional = self._convert_to_int(
                    float(item.tick_size) * float(item.lot_size) * multiplier
                )

                with get_db_session() as s:
                    result = s.exec(
                        select(SymbolTable).where(SymbolTable.id == symbol)
                    ).first()
                    if result:
                        self.upsert_exchange_link(
                            s,
                            symbol=symbol,
                            exchange_id=ExchangeId.KUCOIN,
                            min_notional=min_notional,
                            price_precision=price_precision,
                            qty_precision=qty_precision,
                            # Futures report no margin flag; keep the spot value.
                            is_margin_trading_allowed=None,
                            multiplier=multiplier,
                        )
                    else:
                        self.add_symbol(
                            symbol=symbol,
                            quote_asset=item.quote_currency,
                            base_asset=item.base_currency,
                            exchange_id=ExchangeId.KUCOIN,
                            active=active,
                            price_precision=price_precision,
                            qty_precision=qty_precision,
                            min_notional=min_notional,
                            multiplier=multiplier,
                        )
                        # ensure exchange link added in same session
                        self.upsert_exchange_link(
                            s,
                            symbol=symbol,
                            exchange_id=ExchangeId.KUCOIN,
                            min_notional=min_notional,
                            price_precision=price_precision,
                            qty_precision=qty_precision,
                            # Futures report no margin flag; keep the spot value.
                            is_margin_trading_allowed=None,
                            multiplier=multiplier,
                        )

        self.sync_futures_listing(listed)

    def sync_futures_listing(self, listed: set[str]) -> None:
        """
        Match the active flag of stored futures contracts to KuCoin's listing.

        KuCoin's active-contracts endpoint omits delisted contracts, so a stored
        contract missing from it can no longer be traded and is deactivated.
        Only contracts deactivated here are reactivated when they are listed
        again; manual blacklists and other reasons are left alone.

        Runs only for USDT, whose `USDTM` suffix is unique to futures. For other
        fiats the futures suffix equals the fiat and would also match spot
        symbols. A missing or sharply shrunken listing (an exchange or network
        fault) is not trusted, so nothing is deactivated from it.
        """
        if self.fiat != "USDT":
            return
        with get_db_session() as s:
            stored = s.exec(
                select(SymbolTable).where(
                    cast(ColumnElement, SymbolTable.id).endswith(FUTURES_SUFFIX)
                )
            ).all()
            active = [row for row in stored if row.active]
            if not listed or len(listed) < len(active) * MIN_TRUSTED_LISTING_RATIO:
                logging.warning(
                    "Skipping futures delisting sync: KuCoin listed %s contracts "
                    "for %s active stored contracts",
                    len(listed),
                    len(active),
                )
                return
            deactivated = []
            reactivated = []
            for row in stored:
                if row.active and row.id not in listed:
                    row.active = False
                    row.blacklist_reason = DELISTED_FUTURES_REASON
                    deactivated.append(row.id)
                elif (
                    not row.active
                    and row.id in listed
                    and row.blacklist_reason == DELISTED_FUTURES_REASON
                ):
                    row.active = True
                    row.blacklist_reason = ""
                    reactivated.append(row.id)
                else:
                    continue
                s.add(row)
        if deactivated or reactivated:
            logging.info(
                "Futures listing sync: deactivated %s %s, reactivated %s %s",
                len(deactivated),
                deactivated,
                len(reactivated),
                reactivated,
            )

    def ingest_spot_data(self, all_raw_symbols: GetAllSymbolsResp):
        for item in all_raw_symbols.data:
            symbol = item.symbol.replace("-", "")
            price_precision = self._convert_to_int(item.price_increment)
            qty_precision = self._convert_to_int(item.base_increment)
            min_notional = float(item.min_funds or item.quote_min_size or 0)

            if not symbol.endswith(self.fiat):
                continue

            if not item.enable_trading or item.symbol.startswith(
                ("DOWN", "UP", "AUD", "EUR", "GBP")
            ):
                continue

            if item.st:
                # assets to be delisted
                try:
                    with get_db_session() as s:
                        result = s.exec(
                            select(SymbolTable).where(SymbolTable.id == symbol)
                        ).first()
                        if result:
                            result.active = False
                            result.blacklist_reason = "At risk to be delisted soon"
                            s.add(result)
                            s.flush()
                            s.refresh(result)
                            self.upsert_exchange_link(
                                s,
                                symbol=symbol,
                                exchange_id=ExchangeId.KUCOIN,
                                min_notional=min_notional,
                                price_precision=price_precision,
                                qty_precision=qty_precision,
                                is_margin_trading_allowed=item.is_margin_enabled,
                            )
                    continue
                except Exception as e:
                    logging.error(f"Error updating delisted symbol {symbol}: {e}")
                    continue

            active = True
            if symbol in ("BTCUSDC", "ETHUSDC", "BNBUSDC"):
                active = False

            if item.quote_currency in list(QuoteAssets):
                with get_db_session() as s:
                    result = s.exec(
                        select(SymbolTable).where(SymbolTable.id == symbol)
                    ).first()
                    if result:
                        self.upsert_exchange_link(
                            s,
                            symbol=symbol,
                            exchange_id=ExchangeId.KUCOIN,
                            min_notional=min_notional,
                            price_precision=price_precision,
                            qty_precision=qty_precision,
                            is_margin_trading_allowed=item.is_margin_enabled,
                        )
                    else:
                        self.add_symbol(
                            symbol=symbol,
                            quote_asset=item.quote_currency,
                            base_asset=item.base_currency,
                            exchange_id=ExchangeId.KUCOIN,
                            active=active,
                            price_precision=price_precision,
                            qty_precision=qty_precision,
                            min_notional=min_notional,
                        )
                        # ensure exchange link added in same session
                        self.upsert_exchange_link(
                            s,
                            symbol=symbol,
                            exchange_id=ExchangeId.KUCOIN,
                            min_notional=min_notional,
                            price_precision=price_precision,
                            qty_precision=qty_precision,
                            is_margin_trading_allowed=item.is_margin_enabled,
                        )

    def kucoin_symbols_ingestion(self):
        all_spot_symbols = self.kucoin_api.get_all_symbols()
        all_future_symbols = (
            self.kucoin_futures_api.futures_market_api.get_all_symbols()
        )

        self.ingest_spot_data(all_spot_symbols)
        self.ingest_futures_data(all_future_symbols)

    def etl_symbols_ingestion(self, delete_existing: bool = False):
        if delete_existing:
            # TRUNCATE in its own fresh session so it never conflicts with earlier SELECTs
            with get_db_session() as s:
                s.execute(text("TRUNCATE TABLE symbol CASCADE"))

        exchange_id = self.autotrade_settings.exchange_id

        if exchange_id == ExchangeId.BINANCE:
            self.binance_symbols_ingestion()
            logging.info("Binance symbols ingestion completed.")
        elif exchange_id == ExchangeId.KUCOIN:
            self.kucoin_symbols_ingestion()
            logging.info("Kucoin symbols ingestion completed.")
        else:
            logging.warning(
                "Skipping symbols ingestion for unsupported exchange %s",
                exchange_id,
            )
