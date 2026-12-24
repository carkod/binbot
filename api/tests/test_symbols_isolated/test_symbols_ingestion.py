"""
Tests for symbol catalog ingestion and listing reconciliation.
"""

import pytest
from types import SimpleNamespace
from requests.exceptions import Timeout
from sqlmodel import Session, select
from api.bots.routes import inactive_symbol_message
from api.databases.symbol_catalog import CatalogSymbol
from api.databases.symbols_etl import SymbolDataEtl
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable
from api.symbols.models import SymbolRequestPayload
from pybinbot import ExchangeId, MarketType


@pytest.fixture(autouse=True)
def _patch_symbol_crud_apis(monkeypatch):
    from types import SimpleNamespace

    class DummyKucoinFutures:
        def __init__(self, *args, **kwargs):
            pass

        def get_all_symbols(self):
            items = [
                SimpleNamespace(
                    symbol="BTC-USDC",
                    enable_trading=True,
                    st=False,
                    base_min_size="0.001",
                    price_increment="0.01",
                    base_increment="0.0001",
                    quote_currency="USDC",
                    base_currency="BTC",
                    is_margin_enabled=True,
                ),
                SimpleNamespace(
                    symbol="BTC-TRY",
                    enable_trading=True,
                    st=False,
                    base_min_size="0.001",
                    price_increment="0.01",
                    base_increment="0.0001",
                    quote_currency="TRY",
                    base_currency="BTC",
                    is_margin_enabled=True,
                ),
            ]
            return SimpleNamespace(data=items)

    monkeypatch.setattr(
        "api.databases.crud.symbols_crud.KucoinFutures", DummyKucoinFutures
    )


def test_upsert_exchange_link_refreshes_stale_multiplier(create_symbol_test_tables):
    """
    A futures contract multiplier left at the migration's 1.0 backfill must be
    corrected to the exchange's real value on re-ingestion, otherwise every
    notional and PnL figure derived from it stays silently wrong.
    """
    with Session(create_symbol_test_tables) as session:
        session.add(SymbolTable(id="DASHUSDTM", quote_asset="USDT", base_asset="DASH"))
        session.add(
            SymbolExchangeTable(
                symbol_id="DASHUSDTM",
                exchange_id=ExchangeId.KUCOIN,
                min_notional=5,
                price_precision=3,
                qty_precision=1,
                is_margin_trading_allowed=False,
                multiplier=1.0,
            )
        )
        session.commit()

        SymbolDataEtl().upsert_exchange_link(
            session,
            symbol="DASHUSDTM",
            exchange_id=ExchangeId.KUCOIN,
            min_notional=99,
            price_precision=8,
            qty_precision=8,
            is_margin_trading_allowed=True,
            multiplier=0.01,
        )
        session.commit()

        links = session.exec(
            select(SymbolExchangeTable).where(
                SymbolExchangeTable.symbol_id == "DASHUSDTM"
            )
        ).all()

        assert len(links) == 1
        assert links[0].multiplier == 0.01
        # Re-ingestion is the source of truth for what the exchange accepts.
        assert links[0].price_precision == 8
        assert links[0].qty_precision == 8
        assert links[0].is_margin_trading_allowed is True
        assert links[0].min_notional == 99


def test_upsert_exchange_link_without_multiplier_keeps_stored_value(
    create_symbol_test_tables,
):
    """
    Spot/margin ingestion reports no contract multiplier, so it must leave a
    stored futures multiplier untouched rather than resetting it to 1.0.
    """
    with Session(create_symbol_test_tables) as session:
        session.add(SymbolTable(id="ZENUSDTM", quote_asset="USDT", base_asset="ZEN"))
        session.add(
            SymbolExchangeTable(
                symbol_id="ZENUSDTM",
                exchange_id=ExchangeId.KUCOIN,
                min_notional=5,
                price_precision=3,
                qty_precision=1,
                is_margin_trading_allowed=False,
                multiplier=0.1,
            )
        )
        session.commit()

        SymbolDataEtl().upsert_exchange_link(
            session,
            symbol="ZENUSDTM",
            exchange_id=ExchangeId.KUCOIN,
            min_notional=5,
            price_precision=3,
            qty_precision=1,
            is_margin_trading_allowed=True,
        )
        session.commit()

        link = session.exec(
            select(SymbolExchangeTable).where(
                SymbolExchangeTable.symbol_id == "ZENUSDTM"
            )
        ).one()

        assert link.multiplier == 0.1


def _contract(
    symbol: str,
    tick_size: float = 0.0001,
    lot_size: int = 1,
    expire_date: int | None = None,
    market_stage: str = "NORMAL",
    status: str = "Open",
):
    return SimpleNamespace(
        symbol=symbol,
        quote_currency="USDT",
        base_currency=symbol.removesuffix("USDTM"),
        tick_size=tick_size,
        lot_size=lot_size,
        multiplier=1.0,
        expire_date=expire_date,
        market_stage=market_stage,
        status=status,
    )


def _listing(contracts):
    """Shape of the SDK response: models plus the raw payload with marketStage."""
    return SimpleNamespace(
        data=contracts,
        common_response=SimpleNamespace(
            data=[
                {"symbol": c.symbol, "marketStage": c.market_stage} for c in contracts
            ]
        ),
    )


@pytest.fixture
def futures_etl(create_symbol_test_tables):
    """A USDT futures ingester over a database with no futures contracts."""
    with Session(create_symbol_test_tables) as session:
        for link in session.exec(
            select(SymbolExchangeTable).where(
                SymbolExchangeTable.symbol_id.endswith("USDTM")
            )
        ).all():
            session.delete(link)
        for row in session.exec(
            select(SymbolTable).where(SymbolTable.id.endswith("USDTM"))
        ).all():
            session.delete(row)
        session.commit()
    etl = SymbolDataEtl()
    etl.fiat = "USDT"
    return etl


def _store_contract(
    engine, symbol, *, active=True, reason="", price_precision=4, listing_reason=""
):
    with Session(engine) as session:
        session.add(
            SymbolTable(
                id=symbol,
                quote_asset="USDT",
                base_asset=symbol.removesuffix("USDTM"),
                active=active,
                blacklist_reason=reason,
            )
        )
        session.add(
            SymbolExchangeTable(
                symbol_id=symbol,
                exchange_id=ExchangeId.KUCOIN,
                min_notional=4,
                price_precision=price_precision,
                qty_precision=0,
                is_margin_trading_allowed=False,
                multiplier=1.0,
                listing_reason=listing_reason,
            )
        )
        session.commit()


def _row(engine, symbol):
    with Session(engine) as session:
        return session.exec(select(SymbolTable).where(SymbolTable.id == symbol)).one()


def _link(engine, symbol, exchange_id=ExchangeId.KUCOIN):
    with Session(engine) as session:
        return session.exec(
            select(SymbolExchangeTable)
            .where(SymbolExchangeTable.symbol_id == symbol)
            .where(SymbolExchangeTable.exchange_id == exchange_id)
        ).one()


def _reason(engine, symbol, exchange_id=ExchangeId.KUCOIN):
    return _link(engine, symbol, exchange_id).listing_reason


def test_reingest_refreshes_a_narrowed_tick_size(
    create_symbol_test_tables, futures_etl
):
    """KuCoin made ACE's tick finer (0.0001 -> 0.00001); the stored precision follows."""
    _store_contract(create_symbol_test_tables, "ACEUSDTM", price_precision=4)

    futures_etl.ingest_futures_data(
        _listing([_contract("ACEUSDTM", tick_size=0.00001)])
    )

    assert _link(create_symbol_test_tables, "ACEUSDTM").price_precision == 5


def test_futures_reingest_keeps_the_spot_margin_flag(
    create_symbol_test_tables, futures_etl
):
    _store_contract(create_symbol_test_tables, "ZILUSDTM")
    with Session(create_symbol_test_tables) as session:
        link = session.exec(
            select(SymbolExchangeTable).where(
                SymbolExchangeTable.symbol_id == "ZILUSDTM"
            )
        ).one()
        link.is_margin_trading_allowed = True
        session.add(link)
        session.commit()

    futures_etl.ingest_futures_data(_listing([_contract("ZILUSDTM")]))

    assert (
        _link(create_symbol_test_tables, "ZILUSDTM").is_margin_trading_allowed is True
    )


def test_delisted_contracts_are_deactivated_and_relisted_ones_return(
    create_symbol_test_tables, futures_etl
):
    engine = create_symbol_test_tables
    _store_contract(engine, "LIVEUSDTM")
    _store_contract(engine, "GONEUSDTM")
    _store_contract(engine, "BACKUSDTM", listing_reason="Delisted from KuCoin futures")
    _store_contract(engine, "MANUALUSDTM", active=False, reason="Manual blacklist")

    futures_etl.ingest_futures_data(
        _listing([_contract(s) for s in ("LIVEUSDTM", "BACKUSDTM", "MANUALUSDTM")])
    )

    assert _reason(engine, "LIVEUSDTM") == ""
    assert _reason(engine, "GONEUSDTM") == "Delisted from KuCoin futures"
    assert _reason(engine, "BACKUSDTM") == ""
    # The listing state lives on the KuCoin link; the shared symbol keeps
    # only the operator blacklist.
    assert _row(engine, "GONEUSDTM").active is True
    manual = _row(engine, "MANUALUSDTM")
    assert manual.active is False and manual.blacklist_reason == "Manual blacklist"


@pytest.mark.parametrize("listing", [[], ["ONEUSDTM"]])
def test_an_empty_or_shrunken_listing_deactivates_nothing(
    create_symbol_test_tables, futures_etl, listing
):
    engine = create_symbol_test_tables
    for symbol in ("ONEUSDTM", "TWOUSDTM", "THREEUSDTM"):
        _store_contract(engine, symbol)

    futures_etl.ingest_futures_data(_listing([_contract(s) for s in listing]))

    assert all(_reason(engine, s) == "" for s in ("ONEUSDTM", "TWOUSDTM", "THREEUSDTM"))


def test_listing_sync_only_runs_for_usdt(create_symbol_test_tables, futures_etl):
    """For other fiats the futures suffix would also match spot symbols."""
    _store_contract(create_symbol_test_tables, "KEEPUSDTM")
    futures_etl.fiat = "USDC"

    futures_etl.sync_futures_listing({"OTHERUSDTM"})

    assert _reason(create_symbol_test_tables, "KEEPUSDTM") == ""


SNXX_EXPIRY_MS = 1796626800000  # 2026-12-07 07:00 UTC


def test_scheduled_delisting_deactivates_now_whatever_the_date(
    create_symbol_test_tables, futures_etl
):
    """New trades stop as soon as KuCoin schedules the delisting."""
    engine = create_symbol_test_tables
    _store_contract(engine, "SNXXUSDTM")
    _store_contract(engine, "LIVEUSDTM")

    futures_etl.ingest_futures_data(
        _listing(
            [_contract("SNXXUSDTM", expire_date=SNXX_EXPIRY_MS), _contract("LIVEUSDTM")]
        )
    )

    assert _reason(engine, "SNXXUSDTM") == (
        "KuCoin futures delisting scheduled for 2026-12-07 07:00 UTC"
    )
    assert _reason(engine, "LIVEUSDTM") == ""


def test_scheduled_delisting_becomes_delisted_and_cancellation_reactivates(
    create_symbol_test_tables, futures_etl
):
    engine = create_symbol_test_tables
    _store_contract(engine, "SNXXUSDTM")
    _store_contract(engine, "LIVEUSDTM")
    scheduled = [
        _contract("SNXXUSDTM", expire_date=SNXX_EXPIRY_MS),
        _contract("LIVEUSDTM"),
    ]
    futures_etl.ingest_futures_data(_listing(scheduled))

    # The schedule is withdrawn: the contract can take new trades again.
    futures_etl.ingest_futures_data(
        _listing([_contract("SNXXUSDTM"), _contract("LIVEUSDTM")])
    )
    assert _reason(engine, "SNXXUSDTM") == ""

    # Scheduled again, then removed from the listing: the reason follows.
    futures_etl.ingest_futures_data(_listing(scheduled))
    futures_etl.ingest_futures_data(_listing([_contract("LIVEUSDTM")]))
    assert _reason(engine, "SNXXUSDTM") == "Delisted from KuCoin futures"


def test_pre_market_contracts_are_skipped_until_they_trade_normally(
    create_symbol_test_tables, futures_etl
):
    engine = create_symbol_test_tables
    _store_contract(engine, "LIVEUSDTM")
    _store_contract(engine, "OURAUSDTM")

    futures_etl.ingest_futures_data(
        _listing(
            [
                _contract("LIVEUSDTM"),
                _contract("OURAUSDTM", market_stage="PRE_MARKET"),
                _contract("OPENAIUSDTM", market_stage="PRE_MARKET"),
            ]
        )
    )

    # Not ingested while pre-market; an already stored one stops taking trades.
    with Session(engine) as session:
        assert session.get(SymbolTable, "OPENAIUSDTM") is None
    assert _reason(engine, "OURAUSDTM") == "KuCoin futures pre-market"

    futures_etl.ingest_futures_data(
        _listing(
            [
                _contract("LIVEUSDTM"),
                _contract("OURAUSDTM"),
                _contract("OPENAIUSDTM"),
            ]
        )
    )

    assert _reason(engine, "OURAUSDTM") == ""
    assert _row(engine, "OPENAIUSDTM").active is True
    assert _reason(engine, "OPENAIUSDTM") == ""


def test_intentionally_inactive_symbols_are_never_reactivated(
    create_symbol_test_tables, futures_etl
):
    """BTC and ETH futures are stored inactive on purpose, with no reason."""
    engine = create_symbol_test_tables
    _store_contract(engine, "LIVEUSDTM")
    _store_contract(engine, "XBTUSDTM", active=False)

    futures_etl.ingest_futures_data(
        _listing([_contract("LIVEUSDTM"), _contract("XBTUSDTM")])
    )

    assert _row(engine, "XBTUSDTM").active is False


def test_futures_reingest_replaces_the_old_min_notional_with_none(
    create_symbol_test_tables, futures_etl
):
    """The old value was a decimal count (e.g. 20) that grid sizing read as USDT."""
    engine = create_symbol_test_tables
    _store_contract(engine, "LIVEUSDTM")
    with Session(engine) as session:
        link = session.exec(
            select(SymbolExchangeTable).where(
                SymbolExchangeTable.symbol_id == "LIVEUSDTM"
            )
        ).one()
        link.min_notional = 20
        session.add(link)
        session.commit()

    futures_etl.ingest_futures_data(_listing([_contract("LIVEUSDTM")]))

    # Futures have no minimum notional; one lot is the smallest order.
    assert _link(engine, "LIVEUSDTM").min_notional == 0


def test_reingest_stores_the_exact_tick_and_lot_size(
    create_symbol_test_tables, futures_etl
):
    """A tick that is not a power of ten cannot be described by a decimal count."""
    engine = create_symbol_test_tables
    _store_contract(engine, "ODDUSDTM")

    futures_etl.ingest_futures_data(
        _listing([_contract("ODDUSDTM", tick_size=0.05, lot_size=10)])
    )

    link = _link(engine, "ODDUSDTM")
    assert link.tick_size == 0.05 and link.lot_size == 10
    # The decimal counts stay for code that has not moved to the increments.
    assert link.price_precision == 2

    futures_etl.ingest_futures_data(
        _listing([_contract("ODDUSDTM", tick_size=0.01, lot_size=1)])
    )
    link = _link(engine, "ODDUSDTM")
    assert link.tick_size == 0.01 and link.lot_size == 1


def test_new_contract_is_inserted_with_its_increments(
    create_symbol_test_tables, futures_etl
):
    engine = create_symbol_test_tables

    futures_etl.ingest_futures_data(
        _listing([_contract("NEWUSDTM", tick_size=0.0001, lot_size=1)])
    )

    link = _link(engine, "NEWUSDTM")
    assert link.tick_size == 0.0001 and link.lot_size == 1


def test_upsert_without_increments_keeps_stored_ones(create_symbol_test_tables):
    engine = create_symbol_test_tables
    _store_contract(engine, "KEEPUSDTM")
    with Session(engine) as session:
        etl = SymbolDataEtl()
        etl.upsert_exchange_link(
            session,
            symbol="KEEPUSDTM",
            exchange_id=ExchangeId.KUCOIN,
            min_notional=0,
            price_precision=4,
            qty_precision=0,
            is_margin_trading_allowed=None,
            tick_size=0.0001,
            lot_size=1,
        )
        etl.upsert_exchange_link(
            session,
            symbol="KEEPUSDTM",
            exchange_id=ExchangeId.KUCOIN,
            min_notional=0,
            price_precision=4,
            qty_precision=0,
            is_margin_trading_allowed=None,
        )
        session.commit()

    link = _link(engine, "KEEPUSDTM")
    assert link.tick_size == 0.0001 and link.lot_size == 1


def test_symbol_reads_return_the_stored_tick_and_lot_size(
    create_symbol_test_tables, futures_etl
):
    """The API exposes the exact increments so clients can round to the grid."""
    engine = create_symbol_test_tables
    futures_etl.ingest_futures_data(
        _listing([_contract("STEPUSDTM", tick_size=0.05, lot_size=10)])
    )

    # The isolated fixtures configure Binance; these contracts are KuCoin's.
    futures_etl.exchange_id = ExchangeId.KUCOIN
    symbol = futures_etl.get_symbol("STEPUSDTM")
    listed = {row.id: row for row in futures_etl.get_all()}["STEPUSDTM"]

    assert (symbol.tick_size, symbol.lot_size) == (0.05, 10)
    assert (listed.tick_size, listed.lot_size) == (0.05, 10)
    assert _link(engine, "STEPUSDTM").price_precision == symbol.price_precision == 2


def test_reingest_refreshes_binance_even_when_okx_is_unavailable(
    create_symbol_test_tables, monkeypatch
):
    etl = SymbolDataEtl()
    assert etl.autotrade_settings.exchange_id == ExchangeId.BINANCE
    spot_listing = SimpleNamespace(data=[])
    futures_listing = _listing([])
    monkeypatch.setattr(
        etl, "kucoin_api", SimpleNamespace(get_all_symbols=lambda: spot_listing)
    )
    monkeypatch.setattr(
        etl,
        "kucoin_futures_api",
        SimpleNamespace(
            futures_market_api=SimpleNamespace(get_all_symbols=lambda: futures_listing)
        ),
    )
    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(
        etl, "ingest_spot_data", lambda listing: calls.append(("spot", listing))
    )
    monkeypatch.setattr(
        etl, "ingest_futures_data", lambda listing: calls.append(("futures", listing))
    )
    binance_catalog = [
        CatalogSymbol(
            symbol_id="NEWBINANCEUSDC",
            instrument_id="NEWBINANCEUSDC",
            base_asset="NEWBINANCE",
            quote_asset="USDC",
            tick_size=0.01,
            lot_size=0.1,
            min_size=0.5,
        )
    ]
    monkeypatch.setattr(
        "api.databases.symbols_etl.get_binance_catalog", lambda fiat: binance_catalog
    )

    def unavailable_okx(fiat):
        raise Timeout("OKX catalog unavailable")

    monkeypatch.setattr("api.databases.symbols_etl.get_okx_catalog", unavailable_okx)

    etl.etl_symbols_ingestion()
    etl.etl_symbols_ingestion()

    assert calls == [("spot", spot_listing), ("futures", futures_listing)] * 2
    link = _link(create_symbol_test_tables, "NEWBINANCEUSDC", ExchangeId.BINANCE)
    assert link.exchange_id == ExchangeId.BINANCE
    assert (link.tick_size, link.lot_size, link.min_size) == (0.01, 0.1, 0.5)


def test_okx_reingest_adds_links_to_shared_symbols_and_creates_new_symbols(
    create_symbol_test_tables, spot_etl, monkeypatch
):
    engine = create_symbol_test_tables
    _store_spot(engine, "SHAREDUSDT", active=False, reason="Manual blacklist")
    catalog = [
        CatalogSymbol(
            symbol_id="SHAREDUSDT",
            instrument_id="SHARED-USDT",
            base_asset="SHARED",
            quote_asset="USDT",
            tick_size=0.01,
            lot_size=0.05,
            min_size=0.25,
        ),
        CatalogSymbol(
            symbol_id="OKXONLYUSDTM",
            instrument_id="OKXONLY-USDT-SWAP",
            base_asset="OKXONLY",
            quote_asset="USDT",
            tick_size=0.01,
            lot_size=0.1,
            min_size=0.5,
            multiplier=0.01,
            market_type=MarketType.FUTURES,
        ),
    ]
    monkeypatch.setattr(
        spot_etl,
        "kucoin_api",
        SimpleNamespace(get_all_symbols=lambda: _spot_listing([])),
    )
    monkeypatch.setattr(
        spot_etl,
        "kucoin_futures_api",
        SimpleNamespace(
            futures_market_api=SimpleNamespace(get_all_symbols=lambda: _listing([]))
        ),
    )
    monkeypatch.setattr(
        "api.databases.symbols_etl.get_binance_catalog", lambda fiat: []
    )
    monkeypatch.setattr(
        "api.databases.symbols_etl.get_okx_catalog", lambda fiat: catalog
    )

    spot_etl.etl_symbols_ingestion()
    catalog[0].tick_size = 0.001
    spot_etl.etl_symbols_ingestion()

    # KuCoin can reconcile its own futures without deactivating an OKX-only contract.
    _store_contract(engine, "KUCOINONLYUSDTM")
    spot_etl.sync_futures_listing({"KUCOINONLYUSDTM", "ANOTHERUSDTM"})

    shared = _row(engine, "SHAREDUSDT")
    assert (shared.active, shared.blacklist_reason) == (False, "Manual blacklist")
    with Session(engine) as session:
        links = session.exec(
            select(SymbolExchangeTable).where(
                SymbolExchangeTable.symbol_id == "SHAREDUSDT"
            )
        ).all()
        assert sorted(link.exchange_id.value for link in links) == ["kucoin", "okx"]
        okx = next(link for link in links if link.exchange_id.value == "okx")
        assert (okx.instrument_id, okx.tick_size, okx.min_size) == (
            "SHARED-USDT",
            0.001,
            0.25,
        )
    assert _row(engine, "OKXONLYUSDTM").active is True
    future = _link(engine, "OKXONLYUSDTM", ExchangeId.OKX)
    assert future.exchange_id.value == "okx"
    assert (future.lot_size, future.min_size, future.multiplier) == (0.1, 0.5, 0.01)


def test_symbol_list_returns_the_configured_exchange_values_not_a_stale_link(
    create_symbol_test_tables, futures_etl
):
    """A symbol Binance once stored keeps that link; the list must still show
    the KuCoin increments the reingest refreshes."""
    engine = create_symbol_test_tables
    with Session(engine) as session:
        session.add(SymbolTable(id="DUALUSDT", quote_asset="USDT", base_asset="DUAL"))
        session.add(
            SymbolExchangeTable(
                symbol_id="DUALUSDT",
                exchange_id=ExchangeId.BINANCE,
                price_precision=8,
                qty_precision=8,
            )
        )
        session.add(
            SymbolExchangeTable(
                symbol_id="DUALUSDT",
                exchange_id=ExchangeId.KUCOIN,
                price_precision=2,
                qty_precision=4,
                tick_size=0.05,
                lot_size=0.0001,
            )
        )
        session.commit()

    futures_etl.exchange_id = ExchangeId.KUCOIN
    listed = {row.id: row for row in futures_etl.get_all()}["DUALUSDT"]

    assert listed.exchange_id == ExchangeId.KUCOIN
    assert (listed.price_precision, listed.tick_size, listed.lot_size) == (
        2,
        0.05,
        0.0001,
    )


SNXX_REASON = "KuCoin futures delisting scheduled for 2026-12-07 07:00 UTC"


@pytest.mark.parametrize(
    "contracts",
    [
        # Schedule unchanged, schedule withdrawn, and contract gone from the list.
        [_contract("SNXXUSDTM", expire_date=SNXX_EXPIRY_MS), _contract("LIVEUSDTM")],
        [_contract("SNXXUSDTM"), _contract("LIVEUSDTM")],
        [_contract("LIVEUSDTM")],
    ],
    ids=["unchanged", "withdrawn", "removed"],
)
def test_the_listing_sync_never_changes_an_operator_blacklist(
    create_symbol_test_tables, futures_etl, contracts
):
    engine = create_symbol_test_tables
    _store_contract(engine, "LIVEUSDTM")
    _store_contract(engine, "SNXXUSDTM", active=False, reason="Manual blacklist")

    futures_etl.ingest_futures_data(_listing(contracts))

    row = _row(engine, "SNXXUSDTM")
    assert row.active is False
    assert row.blacklist_reason == "Manual blacklist"


@pytest.mark.parametrize("status", ["Closed", "Paused", "CancelOnly", "BeingSettled"])
def test_an_active_contract_that_is_not_open_is_deactivated(
    create_symbol_test_tables, futures_etl, status
):
    engine = create_symbol_test_tables
    _store_contract(engine, "LIVEUSDTM")
    _store_contract(engine, "ABCUSDTM")

    futures_etl.ingest_futures_data(
        _listing([_contract("LIVEUSDTM"), _contract("ABCUSDTM", status=status)])
    )

    assert _reason(engine, "ABCUSDTM") == f"KuCoin futures status {status}"
    assert _reason(engine, "LIVEUSDTM") == ""


def test_a_delisted_contract_returned_as_closed_is_not_reactivated(
    create_symbol_test_tables, futures_etl
):
    """Present in the response is not the same as tradable."""
    engine = create_symbol_test_tables
    _store_contract(engine, "LIVEUSDTM")
    _store_contract(engine, "ABCUSDTM", listing_reason="Delisted from KuCoin futures")

    futures_etl.ingest_futures_data(
        _listing([_contract("LIVEUSDTM"), _contract("ABCUSDTM", status="Closed")])
    )

    assert _reason(engine, "ABCUSDTM") == "KuCoin futures status Closed"


def test_a_closed_contract_is_not_inserted_and_opens_again_later(
    create_symbol_test_tables, futures_etl
):
    engine = create_symbol_test_tables
    _store_contract(engine, "LIVEUSDTM")

    futures_etl.ingest_futures_data(
        _listing([_contract("LIVEUSDTM"), _contract("NEWUSDTM", status="Closed")])
    )
    with Session(engine) as session:
        assert session.get(SymbolTable, "NEWUSDTM") is None

    futures_etl.ingest_futures_data(
        _listing([_contract("LIVEUSDTM"), _contract("NEWUSDTM")])
    )
    assert _row(engine, "NEWUSDTM").active is True
    assert _reason(engine, "NEWUSDTM") == ""


def test_a_contract_that_opens_again_is_reactivated(
    create_symbol_test_tables, futures_etl
):
    engine = create_symbol_test_tables
    _store_contract(engine, "LIVEUSDTM")
    _store_contract(engine, "ABCUSDTM", listing_reason="KuCoin futures status Paused")

    futures_etl.ingest_futures_data(
        _listing([_contract("LIVEUSDTM"), _contract("ABCUSDTM")])
    )

    assert _reason(engine, "ABCUSDTM") == ""


def test_a_closed_contract_with_an_expiry_reports_its_status(
    create_symbol_test_tables, futures_etl
):
    engine = create_symbol_test_tables
    _store_contract(engine, "LIVEUSDTM")
    _store_contract(engine, "ABCUSDTM")

    futures_etl.ingest_futures_data(
        _listing(
            [
                _contract("LIVEUSDTM"),
                _contract("ABCUSDTM", status="Closed", expire_date=SNXX_EXPIRY_MS),
            ]
        )
    )

    assert _reason(engine, "ABCUSDTM") == "KuCoin futures status Closed"


def test_a_mostly_not_open_listing_is_not_trusted(
    create_symbol_test_tables, futures_etl
):
    """An exchange-wide pause must not switch off the whole universe."""
    engine = create_symbol_test_tables
    symbols = ("ONEUSDTM", "TWOUSDTM", "THREEUSDTM")
    for symbol in symbols:
        _store_contract(engine, symbol)

    futures_etl.ingest_futures_data(
        _listing(
            [_contract("ONEUSDTM")]
            + [_contract(s, status="Paused") for s in symbols[1:]]
        )
    )

    assert all(_reason(engine, s) == "" for s in symbols)


def _spot_pair(
    symbol: str, *, enable_trading: bool = True, st: bool = False, quote="USDT"
):
    base, _, _ = symbol.partition("-")
    return SimpleNamespace(
        symbol=symbol,
        enable_trading=enable_trading,
        st=st,
        price_increment="0.001",
        base_increment="0.01",
        min_funds="0.1",
        quote_min_size="0.1",
        quote_currency=quote,
        base_currency=base,
        is_margin_enabled=False,
    )


def _spot_listing(pairs):
    return SimpleNamespace(data=pairs)


def _store_spot(
    engine,
    symbol,
    *,
    active=True,
    reason="",
    exchange=ExchangeId.KUCOIN,
    listing_reason="",
):
    with Session(engine) as session:
        session.add(
            SymbolTable(
                id=symbol,
                quote_asset="USDT",
                base_asset=symbol.removesuffix("USDT"),
                active=active,
                blacklist_reason=reason,
            )
        )
        session.add(
            SymbolExchangeTable(
                symbol_id=symbol, exchange_id=exchange, listing_reason=listing_reason
            )
        )
        session.commit()


@pytest.fixture
def spot_etl(create_symbol_test_tables):
    """A USDT spot ingester over a database with no USDT spot pairs."""
    with Session(create_symbol_test_tables) as session:
        for row in session.exec(
            select(SymbolTable).where(SymbolTable.id.endswith("USDT"))
        ).all():
            session.delete(row)
        session.commit()
    etl = SymbolDataEtl()
    etl.fiat = "USDT"
    return etl


def test_spot_pairs_kucoin_no_longer_lists_are_deactivated_and_return_when_relisted(
    create_symbol_test_tables, spot_etl
):
    engine = create_symbol_test_tables
    _store_spot(engine, "GONEUSDT")
    _store_spot(engine, "LIVEUSDT")

    spot_etl.ingest_spot_data(_spot_listing([_spot_pair("LIVE-USDT")]))

    assert _reason(engine, "GONEUSDT") == "Delisted from KuCoin spot"
    assert _reason(engine, "LIVEUSDT") == ""

    spot_etl.ingest_spot_data(
        _spot_listing([_spot_pair("LIVE-USDT"), _spot_pair("GONE-USDT")])
    )

    assert _reason(engine, "GONEUSDT") == ""


def test_spot_pairs_with_trading_disabled_are_deactivated(
    create_symbol_test_tables, spot_etl
):
    engine = create_symbol_test_tables
    _store_spot(engine, "HALTUSDT")
    _store_spot(engine, "LIVEUSDT")

    spot_etl.ingest_spot_data(
        _spot_listing(
            [_spot_pair("HALT-USDT", enable_trading=False), _spot_pair("LIVE-USDT")]
        )
    )

    assert _reason(engine, "HALTUSDT") == "KuCoin spot trading disabled"
    assert _reason(engine, "LIVEUSDT") == ""


def test_spot_pairs_at_risk_are_deactivated_and_reactivated_once_cleared(
    create_symbol_test_tables, spot_etl
):
    """KuCoin's `st` flag blocks new trades, including on a pair seen first
    while flagged, and lifting the flag lets the pair trade again."""
    engine = create_symbol_test_tables
    _store_spot(engine, "RISKUSDT")

    spot_etl.ingest_spot_data(
        _spot_listing(
            [_spot_pair("RISK-USDT", st=True), _spot_pair("NEW-USDT", st=True)]
        )
    )

    for symbol in ("RISKUSDT", "NEWUSDT"):
        assert _reason(engine, symbol) == "At risk to be delisted soon"
        assert _row(engine, symbol).active is True
    assert _link(engine, "NEWUSDT").tick_size == 0.001

    spot_etl.ingest_spot_data(
        _spot_listing([_spot_pair("RISK-USDT"), _spot_pair("NEW-USDT")])
    )

    for symbol in ("RISKUSDT", "NEWUSDT"):
        assert _reason(engine, symbol) == ""


def test_spot_sync_leaves_manual_blacklists_and_pairs_kucoin_does_not_judge(
    create_symbol_test_tables, spot_etl
):
    """Only the configured fiat's KuCoin pairs are compared with the listing."""
    engine = create_symbol_test_tables
    _store_spot(engine, "LIVEUSDT")
    _store_spot(engine, "MANUALUSDT", active=False, reason="Manual blacklist")
    _store_spot(engine, "QUIETUSDT", active=False)
    _store_spot(engine, "LEGACYUSDT", exchange=ExchangeId.BINANCE)
    _store_spot(engine, "LIVEBTC")

    spot_etl.ingest_spot_data(_spot_listing([_spot_pair("LIVE-USDT")]))

    assert _row(engine, "MANUALUSDT").blacklist_reason == "Manual blacklist"
    assert _row(engine, "QUIETUSDT").active is False
    assert _row(engine, "QUIETUSDT").blacklist_reason == ""
    assert _reason(engine, "LEGACYUSDT", ExchangeId.BINANCE) == ""
    assert _reason(engine, "LIVEBTC") == ""


@pytest.mark.parametrize("listing", [[], ["ONE-USDT"]])
def test_an_empty_or_shrunken_spot_listing_deactivates_nothing(
    create_symbol_test_tables, spot_etl, listing
):
    engine = create_symbol_test_tables
    for symbol in ("ONEUSDT", "TWOUSDT", "THREEUSDT"):
        _store_spot(engine, symbol)

    spot_etl.ingest_spot_data(_spot_listing([_spot_pair(s) for s in listing]))

    for symbol in ("ONEUSDT", "TWOUSDT", "THREEUSDT"):
        assert _reason(engine, symbol) == ""


AT_RISK = "At risk to be delisted soon"


def _catalog(symbol, market_type=MarketType.SPOT):
    return CatalogSymbol(
        symbol_id=symbol,
        instrument_id=symbol,
        base_asset=symbol.removesuffix("USDTM").removesuffix("USDT"),
        quote_asset="USDT",
        tick_size=0.01,
        lot_size=0.1,
        min_size=0.1,
        market_type=market_type,
    )


def _active_ids(etl, exchange_id):
    etl.exchange_id = exchange_id
    return {symbol.id for symbol in etl.get_all(active=True)}


def test_a_kucoin_listing_restriction_does_not_block_the_binance_link(
    create_symbol_test_tables, spot_etl
):
    """KuCoin flags YGG-USDT at risk while Binance lists YGGUSDT as TRADING."""
    engine = create_symbol_test_tables
    spot_etl.ingest_spot_data(
        _spot_listing([_spot_pair("YGG-USDT", st=True), _spot_pair("LIVE-USDT")])
    )
    spot_etl.store_catalog(
        ExchangeId.BINANCE, [_catalog("YGGUSDT"), _catalog("LIVEUSDT")]
    )

    assert _reason(engine, "YGGUSDT") == AT_RISK
    assert _reason(engine, "YGGUSDT", ExchangeId.BINANCE) == ""
    assert "YGGUSDT" in _active_ids(spot_etl, ExchangeId.BINANCE)
    binance = spot_etl.get_symbol("YGGUSDT")
    assert (binance.active, binance.blacklist_reason) == (True, "")
    assert "YGGUSDT" not in _active_ids(spot_etl, ExchangeId.KUCOIN)
    kucoin = spot_etl.get_symbol("YGGUSDT")
    assert (kucoin.active, kucoin.blacklist_reason) == (False, AT_RISK)
    with Session(engine) as session:
        assert inactive_symbol_message(session, "YGGUSDT", ExchangeId.BINANCE) is None
        assert AT_RISK in (
            inactive_symbol_message(session, "YGGUSDT", ExchangeId.KUCOIN) or ""
        )


def test_an_operator_blacklist_blocks_every_exchange(
    create_symbol_test_tables, spot_etl
):
    engine = create_symbol_test_tables
    _store_spot(engine, "BANUSDT", active=False, reason="Manual blacklist")
    spot_etl.store_catalog(ExchangeId.BINANCE, [_catalog("BANUSDT")])

    with Session(engine) as session:
        for exchange_id in (ExchangeId.KUCOIN, ExchangeId.BINANCE):
            message = inactive_symbol_message(session, "BANUSDT", exchange_id)
            assert message is not None and "Manual blacklist" in message
    assert "BANUSDT" not in _active_ids(spot_etl, ExchangeId.BINANCE)


def test_a_binance_refresh_marks_pairs_it_no_longer_lists_unavailable(
    create_symbol_test_tables, spot_etl
):
    """A pair that changes from TRADING to BREAK leaves the parsed snapshot."""
    engine = create_symbol_test_tables
    _store_spot(engine, "SHAREDUSDT")
    pairs = ["ONEUSDT", "TWOUSDT", "SHAREDUSDT", "BREAKUSDT"]
    spot_etl.store_catalog(ExchangeId.BINANCE, [_catalog(s) for s in pairs])

    spot_etl.store_catalog(
        ExchangeId.BINANCE, [_catalog(s) for s in ("ONEUSDT", "TWOUSDT")]
    )

    for symbol in ("BREAKUSDT", "SHAREDUSDT"):
        assert _reason(engine, symbol, ExchangeId.BINANCE) == (
            "Not trading on Binance spot"
        )
    # Historical metadata stays, and KuCoin's listing of the pair is unchanged.
    assert _link(engine, "BREAKUSDT", ExchangeId.BINANCE).tick_size == 0.01
    assert _reason(engine, "SHAREDUSDT") == ""
    assert _row(engine, "BREAKUSDT").active is True
    assert "BREAKUSDT" not in _active_ids(spot_etl, ExchangeId.BINANCE)
    with Session(engine) as session:
        assert inactive_symbol_message(session, "BREAKUSDT", ExchangeId.BINANCE)

    spot_etl.store_catalog(ExchangeId.BINANCE, [_catalog(s) for s in pairs])

    assert _reason(engine, "BREAKUSDT", ExchangeId.BINANCE) == ""
    assert "BREAKUSDT" in _active_ids(spot_etl, ExchangeId.BINANCE)


def test_an_okx_refresh_reconciles_each_market_against_its_own_snapshot(
    create_symbol_test_tables, spot_etl
):
    engine = create_symbol_test_tables
    spot_etl.store_catalog(
        ExchangeId.OKX,
        [
            _catalog("SOLUSDT"),
            _catalog("SOLUSDTM", MarketType.FUTURES),
            _catalog("ADAUSDTM", MarketType.FUTURES),
        ],
    )

    spot_etl.store_catalog(
        ExchangeId.OKX,
        [_catalog("SOLUSDT"), _catalog("SOLUSDTM", MarketType.FUTURES)],
    )

    assert _reason(engine, "ADAUSDTM", ExchangeId.OKX) == "Not trading on OKX futures"
    assert _reason(engine, "SOLUSDTM", ExchangeId.OKX) == ""
    assert _reason(engine, "SOLUSDT", ExchangeId.OKX) == ""


def test_a_shrunken_catalog_snapshot_changes_no_listing(
    create_symbol_test_tables, spot_etl
):
    engine = create_symbol_test_tables
    pairs = ("ONEUSDT", "TWOUSDT", "THREEUSDT")
    spot_etl.store_catalog(ExchangeId.BINANCE, [_catalog(s) for s in pairs])

    spot_etl.store_catalog(ExchangeId.BINANCE, [_catalog("ONEUSDT")])

    assert all(_reason(engine, s, ExchangeId.BINANCE) == "" for s in pairs)


def test_saving_a_symbol_in_the_terminal_keeps_the_listing_reason_off_the_symbol(
    create_symbol_test_tables, spot_etl
):
    """The terminal sends back the active flag and reason it showed."""
    engine = create_symbol_test_tables
    _store_spot(engine, "YGGUSDT", listing_reason=AT_RISK)
    spot_etl.exchange_id = ExchangeId.KUCOIN
    shown = spot_etl.get_symbol("YGGUSDT")

    saved = spot_etl.edit_symbol_item(
        SymbolRequestPayload(
            symbol=shown.id,
            active=shown.active,
            blacklist_reason=shown.blacklist_reason,
            futures_leverage=2,
            exchange_id=shown.exchange_id,
        )
    )

    row = _row(engine, "YGGUSDT")
    assert (row.active, row.blacklist_reason, row.futures_leverage) == (True, "", 2)
    assert (saved.active, saved.blacklist_reason) == (False, AT_RISK)

    spot_etl.edit_symbol_item(
        SymbolRequestPayload(
            symbol="YGGUSDT",
            active=False,
            blacklist_reason="Manual blacklist",
            exchange_id=ExchangeId.KUCOIN,
        )
    )

    row = _row(engine, "YGGUSDT")
    assert (row.active, row.blacklist_reason) == (False, "Manual blacklist")
