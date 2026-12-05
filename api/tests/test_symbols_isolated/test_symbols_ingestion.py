"""
Tests for symbol ingestion functions to verify TRY symbols are excluded from Binance
"""

import pytest
from types import SimpleNamespace
from unittest.mock import patch, MagicMock
from sqlmodel import Session, select
from api.databases.symbols_etl import SymbolDataEtl
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable
from pybinbot import ExchangeId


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


@pytest.fixture
def mock_binance_exchange_info():
    """Mock Binance exchange info response with TRY symbols"""
    return {
        "symbols": [
            {
                "symbol": "BTCUSDC",
                "status": "TRADING",
                "baseAsset": "BTC",
                "quoteAsset": "USDC",
                "isMarginTradingAllowed": True,
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.00001"},
                    {"filterType": "NOTIONAL", "minNotional": "10.0"},
                ],
            },
            {
                "symbol": "BTCTRY",  # Should be excluded
                "status": "TRADING",
                "baseAsset": "BTC",
                "quoteAsset": "TRY",
                "isMarginTradingAllowed": True,
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.00001"},
                    {"filterType": "NOTIONAL", "minNotional": "10.0"},
                ],
            },
            {
                "symbol": "ETHTRY",  # Should be excluded
                "status": "TRADING",
                "baseAsset": "ETH",
                "quoteAsset": "TRY",
                "isMarginTradingAllowed": True,
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.00001"},
                    {"filterType": "NOTIONAL", "minNotional": "10.0"},
                ],
            },
            {
                "symbol": "ETHUSDC",
                "status": "TRADING",
                "baseAsset": "ETH",
                "quoteAsset": "USDC",
                "isMarginTradingAllowed": True,
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.00001"},
                    {"filterType": "NOTIONAL", "minNotional": "10.0"},
                ],
            },
        ]
    }


def test_binance_symbols_ingestion_excludes_try(
    create_symbol_test_tables, mock_binance_exchange_info
):
    """Test that binance_symbols_ingestion excludes symbols with TRY as quote asset"""
    with patch("api.databases.crud.symbols_crud.BinanceApi") as MockBinanceApi:
        # Create a mock instance
        mock_instance = MagicMock()
        mock_instance.exchange_info.return_value = mock_binance_exchange_info
        MockBinanceApi.return_value = mock_instance

        crud = SymbolDataEtl()
        crud.binance_symbols_ingestion()

        # Verify symbols were added correctly
        all_symbols = crud.get_all()
        symbol_ids = [s.id for s in all_symbols]

        # BTCUSDC and ETHUSDC should be ingested
        assert "BTCUSDC" in symbol_ids
        assert "ETHUSDC" in symbol_ids

        # BTCTRY and ETHTRY should NOT be ingested
        assert "BTCTRY" not in symbol_ids
        assert "ETHTRY" not in symbol_ids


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


def _store_contract(engine, symbol, *, active=True, reason="", price_precision=4):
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
            )
        )
        session.commit()


def _row(engine, symbol):
    with Session(engine) as session:
        return session.exec(select(SymbolTable).where(SymbolTable.id == symbol)).one()


def _link(engine, symbol):
    with Session(engine) as session:
        return session.exec(
            select(SymbolExchangeTable).where(SymbolExchangeTable.symbol_id == symbol)
        ).one()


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
    _store_contract(
        engine, "BACKUSDTM", active=False, reason="Delisted from KuCoin futures"
    )
    _store_contract(engine, "MANUALUSDTM", active=False, reason="Manual blacklist")

    futures_etl.ingest_futures_data(
        _listing([_contract(s) for s in ("LIVEUSDTM", "BACKUSDTM", "MANUALUSDTM")])
    )

    assert _row(engine, "LIVEUSDTM").active is True
    gone = _row(engine, "GONEUSDTM")
    assert gone.active is False
    assert gone.blacklist_reason == "Delisted from KuCoin futures"
    # Only contracts the sync deactivated come back when listed again.
    back = _row(engine, "BACKUSDTM")
    assert back.active is True and back.blacklist_reason == ""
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

    assert all(_row(engine, s).active for s in ("ONEUSDTM", "TWOUSDTM", "THREEUSDTM"))


def test_listing_sync_only_runs_for_usdt(create_symbol_test_tables, futures_etl):
    """For other fiats the futures suffix would also match spot symbols."""
    _store_contract(create_symbol_test_tables, "KEEPUSDTM")
    futures_etl.fiat = "USDC"

    futures_etl.sync_futures_listing({"OTHERUSDTM"})

    assert _row(create_symbol_test_tables, "KEEPUSDTM").active is True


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

    snxx = _row(engine, "SNXXUSDTM")
    assert snxx.active is False
    assert snxx.blacklist_reason == (
        "KuCoin futures delisting scheduled for 2026-12-07 07:00 UTC"
    )
    assert _row(engine, "LIVEUSDTM").active is True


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
    assert _row(engine, "SNXXUSDTM").active is True

    # Scheduled again, then removed from the listing: the reason follows.
    futures_etl.ingest_futures_data(_listing(scheduled))
    futures_etl.ingest_futures_data(_listing([_contract("LIVEUSDTM")]))
    gone = _row(engine, "SNXXUSDTM")
    assert gone.active is False
    assert gone.blacklist_reason == "Delisted from KuCoin futures"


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
    oura = _row(engine, "OURAUSDTM")
    assert oura.active is False and oura.blacklist_reason == "KuCoin futures pre-market"

    futures_etl.ingest_futures_data(
        _listing(
            [
                _contract("LIVEUSDTM"),
                _contract("OURAUSDTM"),
                _contract("OPENAIUSDTM"),
            ]
        )
    )

    assert _row(engine, "OURAUSDTM").active is True
    assert _row(engine, "OPENAIUSDTM").active is True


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


SNXX_REASON = "KuCoin futures delisting scheduled for 2026-12-07 07:00 UTC"


@pytest.mark.parametrize(
    "edited_reason",
    [
        f"{SNXX_REASON} — keep blocked pending review",
        f"Manual: {SNXX_REASON}",
        "KuCoin futures delisting scheduled for next week",
        "Manual blacklist",
    ],
)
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
def test_an_operator_edited_reason_stays_a_manual_blacklist(
    create_symbol_test_tables, futures_etl, edited_reason, contracts
):
    """Inactive for another reason: never rewritten, never reactivated."""
    engine = create_symbol_test_tables
    _store_contract(engine, "LIVEUSDTM")
    _store_contract(engine, "SNXXUSDTM", active=False, reason=edited_reason)

    futures_etl.ingest_futures_data(_listing(contracts))

    row = _row(engine, "SNXXUSDTM")
    assert row.active is False
    assert row.blacklist_reason == edited_reason


def test_the_exact_generated_reason_is_still_managed(
    create_symbol_test_tables, futures_etl
):
    engine = create_symbol_test_tables
    _store_contract(engine, "LIVEUSDTM")
    _store_contract(engine, "SNXXUSDTM", active=False, reason=SNXX_REASON)

    # The exchange withdraws the delisting: the sync-owned row comes back.
    futures_etl.ingest_futures_data(
        _listing([_contract("SNXXUSDTM"), _contract("LIVEUSDTM")])
    )

    row = _row(engine, "SNXXUSDTM")
    assert row.active is True and row.blacklist_reason == ""


def test_an_active_contract_scheduled_for_delisting_is_deactivated_again(
    create_symbol_test_tables, futures_etl
):
    """Enabling a contract by hand does not override KuCoin's delisting."""
    engine = create_symbol_test_tables
    _store_contract(engine, "LIVEUSDTM")
    _store_contract(engine, "SNXXUSDTM", active=True, reason=SNXX_REASON)

    futures_etl.ingest_futures_data(
        _listing(
            [_contract("SNXXUSDTM", expire_date=SNXX_EXPIRY_MS), _contract("LIVEUSDTM")]
        )
    )

    row = _row(engine, "SNXXUSDTM")
    assert row.active is False and row.blacklist_reason == SNXX_REASON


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

    row = _row(engine, "ABCUSDTM")
    assert row.active is False
    assert row.blacklist_reason == f"KuCoin futures status {status}"
    assert _row(engine, "LIVEUSDTM").active is True


def test_a_delisted_contract_returned_as_closed_is_not_reactivated(
    create_symbol_test_tables, futures_etl
):
    """Present in the response is not the same as tradable."""
    engine = create_symbol_test_tables
    _store_contract(engine, "LIVEUSDTM")
    _store_contract(
        engine, "ABCUSDTM", active=False, reason="Delisted from KuCoin futures"
    )

    futures_etl.ingest_futures_data(
        _listing([_contract("LIVEUSDTM"), _contract("ABCUSDTM", status="Closed")])
    )

    row = _row(engine, "ABCUSDTM")
    assert row.active is False
    assert row.blacklist_reason == "KuCoin futures status Closed"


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


def test_a_contract_that_opens_again_is_reactivated(
    create_symbol_test_tables, futures_etl
):
    engine = create_symbol_test_tables
    _store_contract(engine, "LIVEUSDTM")
    _store_contract(
        engine, "ABCUSDTM", active=False, reason="KuCoin futures status Paused"
    )

    futures_etl.ingest_futures_data(
        _listing([_contract("LIVEUSDTM"), _contract("ABCUSDTM")])
    )

    row = _row(engine, "ABCUSDTM")
    assert row.active is True and row.blacklist_reason == ""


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

    assert _row(engine, "ABCUSDTM").blacklist_reason == "KuCoin futures status Closed"


def test_an_edited_status_reason_stays_a_manual_blacklist(
    create_symbol_test_tables, futures_etl
):
    engine = create_symbol_test_tables
    _store_contract(engine, "LIVEUSDTM")
    edited = "KuCoin futures status Paused - keep blocked"
    _store_contract(engine, "ABCUSDTM", active=False, reason=edited)

    futures_etl.ingest_futures_data(
        _listing([_contract("LIVEUSDTM"), _contract("ABCUSDTM")])
    )

    row = _row(engine, "ABCUSDTM")
    assert row.active is False and row.blacklist_reason == edited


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

    assert all(_row(engine, s).active for s in symbols)
