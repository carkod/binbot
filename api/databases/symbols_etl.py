import logging
import re
from datetime import UTC, datetime
from typing import cast

from sqlalchemy import ColumnElement, text
from sqlmodel import select
from api.databases.crud.symbols_crud import SymbolsCrud
from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.tables.symbol_table import SymbolTable
from api.databases.utils import get_db_session
from pybinbot import QuoteAssets, ExchangeId, decimal_places
from kucoin_universal_sdk.generate.spot.market.model_get_all_symbols_resp import (
    GetAllSymbolsResp,
)
from kucoin_universal_sdk.generate.futures.market.model_get_all_symbols_resp import (
    GetAllSymbolsResp as FuturesGetAllSymbolsResp,
)

FUTURES_SUFFIX = "USDTM"
PRE_MARKET_STAGE = "PRE_MARKET"
DELISTED_FUTURES_REASON = "Delisted from KuCoin futures"
PRE_MARKET_FUTURES_REASON = "KuCoin futures pre-market"
SCHEDULED_DELISTING_PREFIX = "KuCoin futures delisting scheduled for"
# A listing below half of the active stored contracts is treated as a fault.
MIN_TRUSTED_LISTING_RATIO = 0.5


STATUS_REASON_PREFIX = "KuCoin futures status"
OPEN_STATUS = "Open"
STATUS_REASON = re.compile(re.escape(STATUS_REASON_PREFIX) + r" [A-Za-z]+")
SCHEDULED_DELISTING_REASON = re.compile(
    re.escape(SCHEDULED_DELISTING_PREFIX) + r" \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC"
)


def is_listing_reason(reason: str) -> bool:
    """True only for a reason exactly as the listing sync generates it.

    The sync may rewrite or clear such a reason. Anything an operator edited,
    even by appending a note to a generated reason, no longer matches in full
    and stays a manual blacklist: it is never rewritten and never reactivated.
    """
    return reason in (
        DELISTED_FUTURES_REASON,
        PRE_MARKET_FUTURES_REASON,
    ) or bool(
        SCHEDULED_DELISTING_REASON.fullmatch(reason) or STATUS_REASON.fullmatch(reason)
    )


def listing_reason(
    symbol: str,
    listed: set[str],
    scheduled: dict[str, int],
    pre_market: set[str],
    not_open: dict[str, str],
) -> str:
    """Why a stored contract cannot take new trades, or "" if it can."""
    if symbol in pre_market:
        return PRE_MARKET_FUTURES_REASON
    if symbol in not_open:
        return f"{STATUS_REASON_PREFIX} {not_open[symbol]}"
    if symbol not in listed:
        return DELISTED_FUTURES_REASON
    if symbol in scheduled:
        expires = datetime.fromtimestamp(scheduled[symbol] / 1000, UTC)
        return f"{SCHEDULED_DELISTING_PREFIX} {expires:%Y-%m-%d %H:%M} UTC"
    return ""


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
        - Skips pre-market contracts and contracts whose status is not Open
          until they trade normally
        - Deactivates contracts KuCoin no longer lists, has scheduled for
          delisting or reports as not Open, and reactivates them if that changes
        """
        futures_suffix = f"{self.fiat}M" if self.fiat == "USDT" else self.fiat
        # The SDK model drops `marketStage`; the raw payload keeps it.
        raw_contracts = (
            all_raw_symbols.common_response.data
            if all_raw_symbols.common_response
            and isinstance(all_raw_symbols.common_response.data, list)
            else []
        )
        market_stages = {
            row.get("symbol"): row.get("marketStage") for row in raw_contracts
        }
        listed: set[str] = set()
        scheduled: dict[str, int] = {}
        pre_market: set[str] = set()
        not_open: dict[str, str] = {}
        for item in all_raw_symbols.data:
            symbol = item.symbol

            if futures_suffix and not symbol.endswith(futures_suffix):
                continue
            if market_stages.get(symbol) == PRE_MARKET_STAGE:
                # Pre-market trading rules make bots fail; ingest once normal.
                pre_market.add(symbol)
                continue
            status = str(getattr(item.status, "value", item.status))
            if status != OPEN_STATUS:
                # KuCoin keeps closed, paused and settling contracts in this
                # response; none of them can take a new order.
                not_open[symbol] = status
                continue
            listed.add(symbol)
            if item.expire_date:
                scheduled[symbol] = item.expire_date

            active = True
            if symbol.startswith(("BTC", "ETH")):
                active = False

            if item.quote_currency in list(QuoteAssets):
                price_precision = decimal_places(item.tick_size)
                qty_precision = decimal_places(item.lot_size)
                tick_size = float(item.tick_size)
                lot_size = float(item.lot_size)
                multiplier = float(item.multiplier)
                # KuCoin futures have no minimum notional: the smallest order is
                # one lot, which sizing already enforces through lot_size.
                min_notional = 0.0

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
                            tick_size=tick_size,
                            lot_size=lot_size,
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
                            tick_size=tick_size,
                            lot_size=lot_size,
                        )

        self.sync_futures_listing(listed, scheduled, pre_market, not_open)

    def sync_futures_listing(
        self,
        listed: set[str],
        scheduled: dict[str, int] | None = None,
        pre_market: set[str] | None = None,
        not_open: dict[str, str] | None = None,
    ) -> None:
        """
        Match the active flag of stored futures contracts to KuCoin's listing.

        A contract is deactivated when KuCoin no longer lists it, has scheduled
        it for delisting (`expireDate` set, whatever the date), trades it in
        pre-market, or reports a status other than Open (Closed, Paused, ...). Open bots keep working: they load symbols with
        `get_symbol`, which ignores `active`. A contract deactivated here is
        reactivated once it is listed normally again; manual blacklists and
        other reasons are never changed.

        Runs only for USDT, whose `USDTM` suffix is unique to futures. For other
        fiats the futures suffix equals the fiat and would also match spot
        symbols. A missing or sharply shrunken listing (an exchange or network
        fault) is not trusted, so nothing is deactivated from it.
        """
        if self.fiat != "USDT":
            return
        scheduled = scheduled or {}
        pre_market = pre_market or set()
        not_open = not_open or {}
        with get_db_session() as s:
            stored = s.exec(
                select(SymbolTable).where(
                    cast(ColumnElement, SymbolTable.id).endswith(FUTURES_SUFFIX)
                )
            ).all()
            active = [row for row in stored if row.active]
            if not listed or len(listed) < len(active) * MIN_TRUSTED_LISTING_RATIO:
                logging.warning(
                    "Skipping futures listing sync: KuCoin listed %s contracts "
                    "for %s active stored contracts",
                    len(listed),
                    len(active),
                )
                return
            deactivated: list[str] = []
            reactivated: list[str] = []
            for row in stored:
                owned = row.active or is_listing_reason(row.blacklist_reason)
                if not owned:
                    continue
                reason = listing_reason(row.id, listed, scheduled, pre_market, not_open)
                if reason:
                    if row.active or row.blacklist_reason != reason:
                        if row.active:
                            deactivated.append(f"{row.id} ({reason})")
                        row.active = False
                        row.blacklist_reason = reason
                        s.add(row)
                elif not row.active:
                    row.active = True
                    row.blacklist_reason = ""
                    reactivated.append(row.id)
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
            price_precision = decimal_places(item.price_increment)
            qty_precision = decimal_places(item.base_increment)
            tick_size = float(item.price_increment)
            lot_size = float(item.base_increment)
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
                                tick_size=tick_size,
                                lot_size=lot_size,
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
                            tick_size=tick_size,
                            lot_size=lot_size,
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
                            tick_size=tick_size,
                            lot_size=lot_size,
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
