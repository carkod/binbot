import logging
from datetime import UTC, datetime
from typing import cast

from collections.abc import Sequence

from sqlalchemy import ColumnElement, CursorResult, delete, exists, or_, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select
from api.databases.crud.symbols_crud import SymbolsCrud
from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.symbol_catalog import (
    CatalogSymbol,
    get_binance_catalog,
    get_hyperliquid_catalog,
    get_okx_catalog,
)
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable
from api.databases.utils import get_db_session
from pybinbot import (
    BinanceErrors,
    ExchangeId,
    HyperliquidErrors,
    MarketType,
    QuoteAssets,
    decimal_places,
)
from requests.exceptions import RequestException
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


def apply_listing_state(
    session: Session,
    market: str,
    stored: Sequence[SymbolTable],
    listed_count: int,
    reasons: dict[str, str],
) -> None:
    """Deactivate stored symbols that one exchange listing does not accept.

    `reasons` gives each stored symbol's reason, "" when it can trade. The
    first reason wins: a symbol that is already inactive with a reason, set by
    an operator or by any exchange's sync, is left as it is. No sync
    reactivates a symbol; an operator does that. A missing or sharply shrunken
    listing (an exchange or network fault) is not trusted, so nothing changes.
    """
    active = [row for row in stored if row.active]
    if not listed_count or listed_count < len(active) * MIN_TRUSTED_LISTING_RATIO:
        logging.warning(
            "Skipping %s listing sync: listed %s symbols for %s active stored symbols",
            market,
            listed_count,
            len(active),
        )
        return
    deactivated: list[str] = []
    for row in stored:
        reason = reasons[row.id]
        if not reason or (not row.active and row.blacklist_reason):
            continue
        # Check the first reason again when the write runs: an operator can
        # save a blacklist after `stored` was read. The read copy stays as it
        # is, so the session never flushes stale values over that save.
        result = cast(
            CursorResult,
            session.execute(
                update(SymbolTable)
                .where(col(SymbolTable.id) == row.id)
                .where(
                    or_(
                        col(SymbolTable.active).is_(True),
                        col(SymbolTable.blacklist_reason) == "",
                    )
                )
                .values(active=False, blacklist_reason=reason)
                .execution_options(synchronize_session=False)
            ),
        )
        if result.rowcount:
            deactivated.append(f"{row.id} ({reason})")
    if deactivated:
        logging.info(
            "%s listing sync: deactivated %s %s",
            market,
            len(deactivated),
            deactivated,
        )


def stored_symbols(
    session: Session, exchange_id: ExchangeId, suffix: str
) -> Sequence[SymbolTable]:
    """Symbols linked to one exchange whose id ends with the market's suffix."""
    exchange_link = exists().where(
        cast(ColumnElement, SymbolExchangeTable.symbol_id == SymbolTable.id)
        & cast(ColumnElement, SymbolExchangeTable.exchange_id == exchange_id)
    )
    return session.exec(
        select(SymbolTable)
        .where(cast(ColumnElement, SymbolTable.id).endswith(suffix))
        .where(exchange_link)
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
                taker_fee_rate = (
                    None if item.taker_fee_rate is None else float(item.taker_fee_rate)
                )
                max_leverage = (
                    None if item.max_leverage is None else int(item.max_leverage)
                )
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
                            instrument_id=symbol,
                            max_leverage=max_leverage,
                            taker_fee_rate=taker_fee_rate,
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
                            instrument_id=symbol,
                            max_leverage=max_leverage,
                            taker_fee_rate=taker_fee_rate,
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
        Deactivate stored KuCoin futures contracts that KuCoin does not accept.

        A contract is deactivated when KuCoin no longer lists it, has scheduled
        it for delisting (`expireDate` set, whatever the date), trades it in
        pre-market, or reports a status other than Open (Closed, Paused, ...).
        Open bots keep working: they load symbols with `get_symbol`, which
        ignores `active`. A symbol that is already inactive with a reason is
        left as it is, and no contract is reactivated automatically.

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
            stored = stored_symbols(s, ExchangeId.KUCOIN, FUTURES_SUFFIX)
            reasons = {
                row.id: listing_reason(row.id, listed, scheduled, pre_market, not_open)
                for row in stored
            }
            apply_listing_state(s, "KuCoin futures", stored, len(listed), reasons)

    def store_catalog(
        self, exchange_id: ExchangeId, catalog: list[CatalogSymbol]
    ) -> None:
        """Upsert each instrument's exchange link and deactivate unlisted symbols.

        Existing symbol settings are kept. For each market in the snapshot, a
        stored symbol linked to this exchange that the snapshot no longer lists
        is deactivated with `Not trading on <Exchange> <market>`. The parsers
        drop instruments that cannot take new orders, so missing means not
        tradable. The rules of `apply_listing_state` apply: a symbol already
        inactive with a reason is kept, and an empty or sharply shrunken
        snapshot changes nothing.
        """
        if not catalog:
            return
        exchange_name = ExchangeId(exchange_id).display_name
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
                                    active=not item.inactive_reason,
                                    blacklist_reason=item.inactive_reason,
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
                    price_significant_figures=item.price_significant_figures,
                    max_leverage=item.max_leverage,
                    taker_fee_rate=item.taker_fee_rate,
                )

            # Futures ids end with their settle currency and M (USDTM on OKX,
            # USDCM on Hyperliquid); spot ids end with the fiat.
            markets = {
                (
                    item.market_type,
                    f"{item.quote_asset}M"
                    if item.market_type == MarketType.FUTURES
                    else self.fiat,
                )
                for item in catalog
            }
            for market_type, suffix in markets:
                listed = {
                    item.symbol_id
                    for item in catalog
                    if item.market_type == market_type
                    and item.symbol_id.endswith(suffix)
                }
                stored = stored_symbols(session, exchange_id, suffix)
                market = f"{exchange_name} {market_type.value.lower()}"
                reasons = {
                    row.id: "" if row.id in listed else f"Not trading on {market}"
                    for row in stored
                }
                apply_listing_state(session, market, stored, len(listed), reasons)
        logging.info("Refreshed %s symbols for %s", len(catalog), exchange_name)

    def etl_symbols_ingestion(self, delete_existing: bool = False):
        """Refresh KuCoin futures and the Binance, OKX and Hyperliquid catalogs.

        KuCoin spot pairs are not ingested: binbot trades KuCoin futures.
        Stored KuCoin spot rows stay as they are and are not refreshed, even
        by a full reset (`delete_existing=True`).
        """
        kucoin_futures = None
        try:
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
            (ExchangeId.HYPERLIQUID, get_hyperliquid_catalog),
        ):
            try:
                catalogs[exchange_id] = get_catalog(self.fiat)
            except (
                RequestException,
                BinanceErrors,
                HyperliquidErrors,
                KeyError,
                TypeError,
                ValueError,
            ):
                if delete_existing:
                    raise
                logging.exception(
                    "Failed to fetch %s symbols", exchange_id.display_name
                )

        # For a full reset, fetch the listings successfully before removing any rows.
        if delete_existing:
            # Keep legacy KuCoin spot symbols: ingestion no longer rebuilds
            # them, and open KuCoin spot and margin bots load them by their
            # KuCoin link. Every other symbol is rebuilt below.
            kucoin_spot = exists().where(
                cast(ColumnElement, SymbolExchangeTable.symbol_id == SymbolTable.id)
                & cast(
                    ColumnElement, SymbolExchangeTable.exchange_id == ExchangeId.KUCOIN
                )
                & ~cast(ColumnElement, SymbolExchangeTable.symbol_id).endswith(
                    FUTURES_SUFFIX
                )
            )
            rebuilt = select(SymbolTable.id).where(~kucoin_spot)
            with get_db_session() as s:
                s.execute(
                    delete(SymbolExchangeTable).where(
                        col(SymbolExchangeTable.symbol_id).in_(rebuilt)
                    )
                )
                s.execute(delete(SymbolTable).where(col(SymbolTable.id).in_(rebuilt)))

        if kucoin_futures is not None:
            self.ingest_futures_data(kucoin_futures)
        for exchange_id, catalog in catalogs.items():
            self.store_catalog(exchange_id, catalog)
