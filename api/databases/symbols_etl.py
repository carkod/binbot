import logging
import re
from datetime import UTC, datetime
from typing import cast

from collections.abc import Sequence

from sqlalchemy import ColumnElement, exists, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select
from api.databases.crud.symbols_crud import SymbolsCrud
from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.symbol_catalog import (
    CatalogSymbol,
    get_binance_catalog,
    get_okx_catalog,
)
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable
from api.databases.utils import get_db_session
from pybinbot import BinanceErrors, QuoteAssets, ExchangeId, decimal_places
from requests.exceptions import RequestException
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


SPOT_DELISTED_REASON = "Delisted from KuCoin spot"
SPOT_DISABLED_REASON = "KuCoin spot trading disabled"
# KuCoin's `st` flag; the text predates the spot listing sync and is kept so
# rows it already deactivated are recognised and reactivated once cleared.
SPOT_AT_RISK_REASON = "At risk to be delisted soon"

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
        SPOT_DELISTED_REASON,
        SPOT_DISABLED_REASON,
        SPOT_AT_RISK_REASON,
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


def spot_listing_reason(
    symbol: str, listed: set[str], disabled: set[str], at_risk: set[str]
) -> str:
    """Why a stored spot pair cannot take new trades, or "" if it can."""
    if symbol not in listed:
        return SPOT_DELISTED_REASON
    if symbol in disabled:
        return SPOT_DISABLED_REASON
    if symbol in at_risk:
        return SPOT_AT_RISK_REASON
    return ""


def apply_listing_state(
    session: Session,
    market: str,
    stored: Sequence[SymbolTable],
    listed_count: int,
    reasons: dict[str, str],
) -> None:
    """Set `active` and `blacklist_reason` of stored rows from a listing.

    `reasons` gives each stored row's listing reason, "" when it can trade.
    Only rows that are active or carry a generated listing reason change: a
    manual blacklist, or a row made inactive on purpose with no reason, is left
    alone. A missing or sharply shrunken listing (an exchange or network fault)
    is not trusted, so nothing changes.
    """
    active = [row for row in stored if row.active]
    if not listed_count or listed_count < len(active) * MIN_TRUSTED_LISTING_RATIO:
        logging.warning(
            "Skipping %s listing sync: KuCoin listed %s symbols for %s active "
            "stored symbols",
            market.lower(),
            listed_count,
            len(active),
        )
        return
    deactivated: list[str] = []
    reactivated: list[str] = []
    for row in stored:
        if not (row.active or is_listing_reason(row.blacklist_reason)):
            continue
        reason = reasons[row.id]
        if reason:
            if row.active or row.blacklist_reason != reason:
                if row.active:
                    deactivated.append(f"{row.id} ({reason})")
                row.active = False
                row.blacklist_reason = reason
                session.add(row)
        elif not row.active:
            row.active = True
            row.blacklist_reason = ""
            reactivated.append(row.id)
            session.add(row)
    if deactivated or reactivated:
        logging.info(
            "%s listing sync: deactivated %s %s, reactivated %s %s",
            market,
            len(deactivated),
            deactivated,
            len(reactivated),
            reactivated,
        )


class SymbolDataEtl(SymbolsCrud):
    """
    Exchange data manipulation to ingest symbols
    data into the database before CRUD operations.
    """

    def __init__(self):
        super().__init__()
        self.autotrade_settings = AutotradeCrud().get_settings()
        self.fiat = self.autotrade_settings.fiat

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
            kucoin_link = exists().where(
                cast(ColumnElement, SymbolExchangeTable.symbol_id == SymbolTable.id)
                & cast(
                    ColumnElement, SymbolExchangeTable.exchange_id == ExchangeId.KUCOIN
                )
            )
            stored = s.exec(
                select(SymbolTable)
                .where(cast(ColumnElement, SymbolTable.id).endswith(FUTURES_SUFFIX))
                .where(kucoin_link)
            ).all()
            reasons = {
                row.id: listing_reason(row.id, listed, scheduled, pre_market, not_open)
                for row in stored
            }
            apply_listing_state(s, "Futures", stored, len(listed), reasons)

    def sync_spot_listing(
        self, listed: set[str], disabled: set[str], at_risk: set[str]
    ) -> None:
        """
        Match the active flag of stored KuCoin spot pairs to KuCoin's listing.

        `listed` holds every pair KuCoin returned in the configured fiat. A
        stored pair is deactivated when KuCoin no longer returns it, has
        disabled its trading, or flags it `st` (at risk of delisting), and is
        reactivated once it trades normally again. Open bots keep working: they
        load symbols with `get_symbol`, which ignores `active`.

        Only pairs in the configured fiat with a KuCoin link are compared:
        KuCoin's response is filtered to that fiat, so other quotes and
        Binance-only rows are not judged by it.
        """
        kucoin_link = exists().where(
            cast(ColumnElement, SymbolExchangeTable.symbol_id == SymbolTable.id)
            & cast(ColumnElement, SymbolExchangeTable.exchange_id == ExchangeId.KUCOIN)
        )
        with get_db_session() as s:
            stored = s.exec(
                select(SymbolTable)
                .where(cast(ColumnElement, SymbolTable.id).endswith(self.fiat))
                .where(kucoin_link)
            ).all()
            reasons = {
                row.id: spot_listing_reason(row.id, listed, disabled, at_risk)
                for row in stored
            }
            apply_listing_state(s, "Spot", stored, len(listed), reasons)

    def ingest_spot_data(self, all_raw_symbols: GetAllSymbolsResp):
        """
        - Inserts new KuCoin spot pairs in the configured fiat and refreshes the
          increments of stored ones
        - Deactivates pairs KuCoin no longer lists, has disabled or flags `st`
          (at risk of delisting), and reactivates them if that changes
        """
        listed: set[str] = set()
        disabled: set[str] = set()
        at_risk: set[str] = set()
        for item in all_raw_symbols.data:
            symbol = item.symbol.replace("-", "")
            if not symbol.endswith(self.fiat):
                continue
            listed.add(symbol)
            if not item.enable_trading:
                disabled.add(symbol)
                continue
            if item.symbol.startswith(("DOWN", "UP", "AUD", "EUR", "GBP")):
                continue
            if item.quote_currency not in list(QuoteAssets):
                continue
            if item.st:
                at_risk.add(symbol)

            price_precision = decimal_places(item.price_increment)
            qty_precision = decimal_places(item.base_increment)
            tick_size = float(item.price_increment)
            lot_size = float(item.base_increment)
            min_notional = float(item.min_funds or item.quote_min_size or 0)

            with get_db_session() as s:
                result = s.exec(
                    select(SymbolTable).where(SymbolTable.id == symbol)
                ).first()
                if not result:
                    # A new `st` pair is stored inactive; the sync keeps it so
                    # until KuCoin clears the flag.
                    self.add_symbol(
                        symbol=symbol,
                        quote_asset=item.quote_currency,
                        base_asset=item.base_currency,
                        exchange_id=ExchangeId.KUCOIN,
                        active=not item.st
                        and symbol not in ("BTCUSDC", "ETHUSDC", "BNBUSDC"),
                        reason=SPOT_AT_RISK_REASON if item.st else "",
                        price_precision=price_precision,
                        qty_precision=qty_precision,
                        min_notional=min_notional,
                    )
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

        self.sync_spot_listing(listed, disabled, at_risk)

    def store_catalog(
        self, exchange_id: ExchangeId, catalog: list[CatalogSymbol]
    ) -> None:
        """Upsert each instrument's exchange link and preserve existing symbol settings."""
        if not catalog:
            return
        with get_db_session() as session:
            for item in sorted(catalog, key=lambda item: item.symbol_id):
                # Lock the symbol while ensuring it has a single link for this venue.
                if (
                    session.get(SymbolTable, item.symbol_id, with_for_update=True)
                    is None
                ):
                    try:
                        with session.begin_nested():
                            session.add(
                                SymbolTable(
                                    id=item.symbol_id,
                                    base_asset=item.base_asset,
                                    quote_asset=item.quote_asset,
                                )
                            )
                    except IntegrityError:
                        # Another refresh may have inserted the same symbol concurrently.
                        if (
                            session.get(
                                SymbolTable, item.symbol_id, with_for_update=True
                            )
                            is None
                        ):
                            raise

                self.upsert_exchange_link(
                    session,
                    symbol=item.symbol_id,
                    exchange_id=exchange_id,
                    min_notional=item.min_notional,
                    price_precision=decimal_places(item.tick_size),
                    qty_precision=decimal_places(item.lot_size),
                    is_margin_trading_allowed=item.is_margin_trading_allowed,
                    multiplier=item.multiplier,
                    tick_size=item.tick_size,
                    lot_size=item.lot_size,
                    instrument_id=item.instrument_id,
                    min_size=item.min_size,
                )
        logging.info("Refreshed %s symbols for %s", len(catalog), exchange_id.value)

    def etl_symbols_ingestion(self, delete_existing: bool = False):
        """Refresh the KuCoin, Binance, and OKX symbol catalogs."""
        kucoin_spot = None
        kucoin_futures = None
        try:
            kucoin_spot = self.kucoin_api.get_all_symbols()
            kucoin_futures = (
                self.kucoin_futures_api.futures_market_api.get_all_symbols()
            )
        except Exception:
            if delete_existing:
                raise
            logging.exception("Failed to fetch KuCoin symbols")

        catalogs: dict[str, list[CatalogSymbol]] = {}
        for exchange, get_catalog in (
            ("Binance", get_binance_catalog),
            ("OKX", get_okx_catalog),
        ):
            try:
                catalogs[exchange] = get_catalog(self.fiat)
            except RequestException, BinanceErrors, KeyError, TypeError, ValueError:
                if delete_existing:
                    raise
                logging.exception("Failed to fetch %s symbols", exchange)

        # For a full reset, fetch the listings successfully before removing any rows.
        if delete_existing:
            with get_db_session() as s:
                s.execute(text("TRUNCATE TABLE symbol CASCADE"))

        if kucoin_spot is not None:
            self.ingest_spot_data(kucoin_spot)
        if kucoin_futures is not None:
            self.ingest_futures_data(kucoin_futures)
        if binance := catalogs.get("Binance"):
            self.store_catalog(ExchangeId.BINANCE, binance)
        if okx := catalogs.get("OKX"):
            self.store_catalog(ExchangeId.OKX, okx)
