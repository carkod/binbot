import logging
from datetime import UTC, datetime
from typing import cast

from collections.abc import Sequence

from sqlalchemy import ColumnElement, text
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
from pybinbot import (
    BinanceErrors,
    ExchangeId,
    MarketType,
    QuoteAssets,
    decimal_places,
)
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
# KuCoin's `st` flag.
SPOT_AT_RISK_REASON = "At risk to be delisted soon"

STATUS_REASON_PREFIX = "KuCoin futures status"
OPEN_STATUS = "Open"
CATALOG_EXCHANGE_NAMES = {ExchangeId.BINANCE: "Binance", ExchangeId.OKX: "OKX"}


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
    stored: Sequence[SymbolExchangeTable],
    listed_count: int,
    reasons: dict[str, str],
) -> None:
    """Set `listing_reason` of stored exchange links from one exchange listing.

    `reasons` gives each stored link's reason by symbol, "" when it can trade.
    Only the links of the exchange that produced the listing are passed in, so
    one exchange never changes another's availability. Operator blacklists live
    on `SymbolTable` and are never touched. A missing or sharply shrunken
    listing (an exchange or network fault) is not trusted, so nothing changes.
    """
    available = [link for link in stored if not link.listing_reason]
    if not listed_count or listed_count < len(available) * MIN_TRUSTED_LISTING_RATIO:
        logging.warning(
            "Skipping %s listing sync: listed %s symbols for %s available "
            "stored symbols",
            market,
            listed_count,
            len(available),
        )
        return
    deactivated: list[str] = []
    reactivated: list[str] = []
    for link in stored:
        reason = reasons[link.symbol_id]
        if link.listing_reason == reason:
            continue
        if reason and not link.listing_reason:
            deactivated.append(f"{link.symbol_id} ({reason})")
        elif not reason:
            reactivated.append(link.symbol_id)
        link.listing_reason = reason
        session.add(link)
    if deactivated or reactivated:
        logging.info(
            "%s listing sync: deactivated %s %s, reactivated %s %s",
            market,
            len(deactivated),
            deactivated,
            len(reactivated),
            reactivated,
        )


def stored_links(
    session: Session, exchange_id: ExchangeId, suffix: str
) -> Sequence[SymbolExchangeTable]:
    """Links of one exchange whose symbol ends with the market's quote suffix."""
    return session.exec(
        select(SymbolExchangeTable)
        .where(SymbolExchangeTable.exchange_id == exchange_id)
        .where(cast(ColumnElement, SymbolExchangeTable.symbol_id).endswith(suffix))
    ).all()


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
        Match the listing state of stored KuCoin futures links to KuCoin's listing.

        A KuCoin link becomes unavailable when KuCoin no longer lists the
        contract, has scheduled it for delisting (`expireDate` set, whatever
        the date), trades it in pre-market, or reports a status other than
        Open (Closed, Paused, ...). It becomes available again once the
        contract is listed normally. Open bots keep working: they load symbols
        with `get_symbol`, which ignores availability. Links of other exchanges
        and operator blacklists on the symbol are never changed.

        Runs only for USDT, whose `USDTM` suffix is unique to futures. For other
        fiats the futures suffix equals the fiat and would also match spot
        symbols. A missing or sharply shrunken listing (an exchange or network
        fault) is not trusted, so nothing is changed from it.
        """
        if self.fiat != "USDT":
            return
        scheduled = scheduled or {}
        pre_market = pre_market or set()
        not_open = not_open or {}
        with get_db_session() as s:
            stored = stored_links(s, ExchangeId.KUCOIN, FUTURES_SUFFIX)
            reasons = {
                link.symbol_id: listing_reason(
                    link.symbol_id, listed, scheduled, pre_market, not_open
                )
                for link in stored
            }
            apply_listing_state(s, "KuCoin futures", stored, len(listed), reasons)

    def sync_spot_listing(
        self, listed: set[str], disabled: set[str], at_risk: set[str]
    ) -> None:
        """
        Match the listing state of stored KuCoin spot links to KuCoin's listing.

        `listed` holds every pair KuCoin returned in the configured fiat. A
        stored KuCoin link becomes unavailable when KuCoin no longer returns the
        pair, has disabled its trading, or flags it `st` (at risk of delisting),
        and available again once it trades normally. Open bots keep working:
        they load symbols with `get_symbol`, which ignores availability.

        Only KuCoin links in the configured fiat are compared: KuCoin's response
        is filtered to that fiat, and other exchanges' links are not judged by it.
        """
        with get_db_session() as s:
            stored = stored_links(s, ExchangeId.KUCOIN, self.fiat)
            reasons = {
                link.symbol_id: spot_listing_reason(
                    link.symbol_id, listed, disabled, at_risk
                )
                for link in stored
            }
            apply_listing_state(s, "KuCoin spot", stored, len(listed), reasons)

    def ingest_spot_data(self, all_raw_symbols: GetAllSymbolsResp):
        """
        - Inserts new KuCoin spot pairs in the configured fiat and refreshes the
          increments of stored ones
        - Marks the KuCoin link unavailable for pairs KuCoin no longer lists,
          has disabled or flags `st` (at risk of delisting), and available
          again if that changes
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
                    # The listing sync below marks a new `st` pair's KuCoin
                    # link unavailable until KuCoin clears the flag.
                    self.add_symbol(
                        symbol=symbol,
                        quote_asset=item.quote_currency,
                        base_asset=item.base_currency,
                        exchange_id=ExchangeId.KUCOIN,
                        active=symbol not in ("BTCUSDC", "ETHUSDC", "BNBUSDC"),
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
        """Upsert each instrument's exchange link and reconcile its listing state.

        Existing symbol settings, including operator blacklists, are kept. For
        each market in the snapshot, a stored link of this exchange that the
        snapshot no longer lists becomes unavailable, and one listed again
        becomes available. The parsers drop instruments that cannot take new
        orders, so missing means not tradable. Other exchanges' links are never
        changed, and an empty or sharply shrunken snapshot changes nothing.
        """
        if not catalog:
            return
        exchange_name = CATALOG_EXCHANGE_NAMES[exchange_id]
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

            for market_type in {item.market_type for item in catalog}:
                listed = {
                    item.symbol_id
                    for item in catalog
                    if item.market_type == market_type
                }
                suffix = (
                    FUTURES_SUFFIX if market_type == MarketType.FUTURES else self.fiat
                )
                stored = stored_links(session, exchange_id, suffix)
                market = f"{exchange_name} {market_type.value.lower()}"
                reasons = {
                    link.symbol_id: (
                        "" if link.symbol_id in listed else f"Not trading on {market}"
                    )
                    for link in stored
                }
                apply_listing_state(session, market, stored, len(listed), reasons)
        logging.info("Refreshed %s symbols for %s", len(catalog), exchange_name)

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

        catalogs: dict[ExchangeId, list[CatalogSymbol]] = {}
        for exchange_id, get_catalog in (
            (ExchangeId.BINANCE, get_binance_catalog),
            (ExchangeId.OKX, get_okx_catalog),
        ):
            try:
                catalogs[exchange_id] = get_catalog(self.fiat)
            except RequestException, BinanceErrors, KeyError, TypeError, ValueError:
                if delete_existing:
                    raise
                logging.exception(
                    "Failed to fetch %s symbols", CATALOG_EXCHANGE_NAMES[exchange_id]
                )

        # For a full reset, fetch the listings successfully before removing any rows.
        if delete_existing:
            with get_db_session() as s:
                s.execute(text("TRUNCATE TABLE symbol CASCADE"))

        if kucoin_spot is not None:
            self.ingest_spot_data(kucoin_spot)
        if kucoin_futures is not None:
            self.ingest_futures_data(kucoin_futures)
        for exchange_id, catalog in catalogs.items():
            self.store_catalog(exchange_id, catalog)
