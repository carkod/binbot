"""Hyperliquid symbol ingestion and the exchange join of symbol reads."""

from types import SimpleNamespace
from typing import Any

import pytest
from pybinbot import ContractSpec, ExchangeId, MarketType
from sqlmodel import Session, select

from api.databases.symbol_catalog import (
    HIP3_INACTIVE_REASON,
    get_hyperliquid_catalog,
    hyperliquid_symbol_id,
)
from api.databases.symbols_etl import SymbolDataEtl
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable

ASSET_CONTEXTS: dict[str, dict[str, dict]] = {
    "": {"BTC": {}, "kPEPE": {}, "STX": {}, "GALA": {}},
    "xyz": {"xyz:TSLA": {}, "xyz:STX": {}, "xyz:GOLD": {}},
}
SPECS = {
    "BTC": (5, 40),
    "kPEPE": (0, 10),
    "STX": (1, 5),
    "GALA": (0, 3),
    "xyz:TSLA": (3, 20),
    "xyz:STX": (2, 10),
    "xyz:GOLD": (4, 25),
}


class FakeHyperliquidPublic:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def get_taker_fee_rate(self, symbol: str) -> float:
        return 0.000864 if ":" in symbol else 0.000432

    def get_asset_contexts(self, dex: str = "") -> dict[str, dict]:
        return ASSET_CONTEXTS[dex]

    def get_contract_spec(self, symbol: str) -> ContractSpec:
        size_decimals, max_leverage = SPECS[symbol]
        lot = 10.0**-size_decimals
        return ContractSpec(
            symbol=symbol,
            settle_currency="USDC",
            multiplier=1.0,
            lot_size=lot,
            min_size=lot,
            tick_size=10.0 ** -(6 - size_decimals),
            max_leverage=max_leverage,
            price_significant_figures=5,
            min_notional=10.0,
        )


@pytest.fixture(autouse=True)
def _offline_clients(monkeypatch):
    monkeypatch.setattr(
        "api.databases.crud.symbols_crud.KucoinFutures",
        lambda *args, **kwargs: SimpleNamespace(),
    )
    monkeypatch.setattr(
        "api.databases.symbol_catalog.HyperliquidFutures", FakeHyperliquidPublic
    )
    monkeypatch.setenv("HYPERLIQUID_WALLET", "0x" + "1" * 40)


@pytest.fixture
def etl(create_symbol_test_tables) -> SymbolDataEtl:
    with Session(create_symbol_test_tables) as session:
        for link in session.exec(
            select(SymbolExchangeTable).where(
                SymbolExchangeTable.symbol_id.endswith("USDCM")
            )
        ).all():
            session.delete(link)
        for row in session.exec(
            select(SymbolTable).where(SymbolTable.id.endswith("USDCM"))
        ).all():
            session.delete(row)
        session.commit()
    return SymbolDataEtl()


def _row(engine, symbol_id: str) -> SymbolTable:
    with Session(engine) as session:
        return session.exec(
            select(SymbolTable).where(SymbolTable.id == symbol_id)
        ).one()


def _link(engine, symbol_id: str) -> SymbolExchangeTable:
    with Session(engine) as session:
        return session.exec(
            select(SymbolExchangeTable)
            .where(SymbolExchangeTable.symbol_id == symbol_id)
            .where(SymbolExchangeTable.exchange_id == ExchangeId.HYPERLIQUID)
        ).one()


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("BTC", "XBTUSDCM"),
        ("GALA", "GALAUSDCM"),
        ("kPEPE", "1000PEPEUSDCM"),
        ("xyz:TSLA", "XYZTSLAUSDCM"),
    ],
)
def test_hyperliquid_symbol_ids(name: str, expected: str) -> None:
    assert hyperliquid_symbol_id(name, "USDC") == expected


def test_catalog_reads_the_main_dex_and_xyz_only() -> None:
    catalog = {item.instrument_id: item for item in get_hyperliquid_catalog("USDT")}

    assert set(catalog) == {"BTC", "kPEPE", "STX", "GALA", "xyz:TSLA", "xyz:GOLD"}


def test_xyz_market_with_a_main_dex_base_is_skipped() -> None:
    """STX is Stacks on the main DEX but Seagate on xyz."""
    names = {item.instrument_id for item in get_hyperliquid_catalog("USDT")}

    assert "STX" in names and "xyz:STX" not in names


@pytest.mark.parametrize(
    ("wallet", "expected"), [("0x" + "1" * 40, (0.000432, 0.000864)), ("", (None,) * 2)]
)
def test_catalog_reads_the_account_taker_fee_only_with_a_wallet(
    monkeypatch, wallet: str, expected: tuple
) -> None:
    monkeypatch.setenv("HYPERLIQUID_WALLET", wallet)

    catalog = {item.instrument_id: item for item in get_hyperliquid_catalog("USDT")}

    assert (catalog["BTC"].taker_fee_rate, catalog["xyz:TSLA"].taker_fee_rate) == (
        expected
    )


def test_ingestion_stores_the_taker_fee_rate(
    etl: SymbolDataEtl, create_symbol_test_tables
) -> None:
    etl.store_catalog(ExchangeId.HYPERLIQUID, get_hyperliquid_catalog("USDT"))

    assert _link(create_symbol_test_tables, "XBTUSDCM").taker_fee_rate == 0.000432


def test_catalog_carries_hyperliquid_price_rules_and_leverage() -> None:
    catalog = {item.instrument_id: item for item in get_hyperliquid_catalog("USDT")}
    gala, pepe, tsla = catalog["GALA"], catalog["kPEPE"], catalog["xyz:TSLA"]

    assert (gala.symbol_id, gala.base_asset, gala.quote_asset) == (
        "GALAUSDCM",
        "GALA",
        "USDC",
    )
    assert (gala.tick_size, gala.lot_size, gala.min_notional) == (1e-06, 1.0, 10.0)
    assert (gala.price_significant_figures, gala.max_leverage) == (5, 3)
    assert gala.market_type == MarketType.FUTURES and gala.inactive_reason == ""
    assert (pepe.symbol_id, pepe.base_asset) == ("1000PEPEUSDCM", "1000PEPE")
    assert tsla.inactive_reason == HIP3_INACTIVE_REASON


def test_ingestion_stores_hyperliquid_links_and_hip3_starts_inactive(
    create_symbol_test_tables, etl
) -> None:
    engine = create_symbol_test_tables

    etl.store_catalog(ExchangeId.HYPERLIQUID, get_hyperliquid_catalog("USDT"))

    gala = _link(engine, "GALAUSDCM")
    assert gala.instrument_id == "GALA"
    assert (gala.price_precision, gala.qty_precision) == (6, 0)
    assert (gala.price_significant_figures, gala.max_leverage) == (5, 3)
    assert gala.min_notional == 10.0
    assert _row(engine, "GALAUSDCM").active is True
    tsla = _row(engine, "XYZTSLAUSDCM")
    assert (tsla.active, tsla.blacklist_reason) == (False, HIP3_INACTIVE_REASON)


def test_an_enabled_hip3_symbol_stays_enabled_on_reingest(
    create_symbol_test_tables, etl
) -> None:
    engine = create_symbol_test_tables
    etl.store_catalog(ExchangeId.HYPERLIQUID, get_hyperliquid_catalog("USDT"))
    with Session(engine) as session:
        tsla = session.get(SymbolTable, "XYZTSLAUSDCM")
        assert tsla is not None
        tsla.active, tsla.blacklist_reason = True, ""
        session.add(tsla)
        session.commit()

    etl.store_catalog(ExchangeId.HYPERLIQUID, get_hyperliquid_catalog("USDT"))

    assert _row(engine, "XYZTSLAUSDCM").active is True


def test_a_market_hyperliquid_drops_is_deactivated(
    create_symbol_test_tables, etl, monkeypatch
) -> None:
    engine = create_symbol_test_tables
    etl.store_catalog(ExchangeId.HYPERLIQUID, get_hyperliquid_catalog("USDT"))
    monkeypatch.setitem(ASSET_CONTEXTS, "", {"BTC": {}, "kPEPE": {}, "STX": {}})

    etl.store_catalog(ExchangeId.HYPERLIQUID, get_hyperliquid_catalog("USDT"))

    gala = _row(engine, "GALAUSDCM")
    assert (gala.active, gala.blacklist_reason) == (
        False,
        "Not trading on Hyperliquid futures",
    )
    assert _row(engine, "XBTUSDCM").active is True


def test_symbol_reads_join_the_configured_exchange_link(
    create_symbol_test_tables, etl
) -> None:
    etl.store_catalog(ExchangeId.HYPERLIQUID, get_hyperliquid_catalog("USDT"))
    etl.exchange_id = ExchangeId.HYPERLIQUID

    pepe = etl.get_symbol("1000PEPEUSDCM")
    listed = {row.id: row for row in etl.get_all(market_type=MarketType.FUTURES)}

    assert (pepe.symbol, pepe.exchange_id) == ("kPEPE", ExchangeId.HYPERLIQUID)
    assert (pepe.price_significant_figures, pepe.max_leverage) == (5, 10)
    assert listed["XYZTSLAUSDCM"].symbol == "xyz:TSLA"


def test_a_symbol_without_a_link_for_the_exchange_is_not_found(
    create_symbol_test_tables, etl
) -> None:
    etl.store_catalog(ExchangeId.HYPERLIQUID, get_hyperliquid_catalog("USDT"))
    etl.exchange_id = ExchangeId.KUCOIN

    with pytest.raises(Exception, match="Symbol not found"):
        etl.get_symbol("GALAUSDCM")


def test_hyperliquid_has_no_spot_market_type(etl) -> None:
    etl.exchange_id = ExchangeId.HYPERLIQUID

    with pytest.raises(NotImplementedError):
        etl.get_all(market_type=MarketType.SPOT)


def test_symbol_endpoints_read_another_exchange_on_request(
    create_symbol_test_tables, etl, client
) -> None:
    """The terminal can list Hyperliquid symbols (to enable xyz markets)
    while the autotrade exchange stays unchanged."""
    etl.store_catalog(ExchangeId.HYPERLIQUID, get_hyperliquid_catalog("USDT"))

    listed = client.get("/symbols", params={"exchange_id": "hyperliquid"}).json()
    one = client.get("/symbol/GALAUSDCM", params={"exchange_id": "hyperliquid"})
    default = client.get("/symbol/GALAUSDCM").json()

    by_id = {row["id"]: row for row in listed["data"]}
    assert by_id["XYZTSLAUSDCM"]["symbol"] == "xyz:TSLA"
    assert by_id["XYZTSLAUSDCM"]["active"] is False
    assert one.json()["data"]["symbol"] == "GALA"
    assert one.json()["data"]["max_leverage"] == 3
    # The configured exchange (Binance in this database) has no GALAUSDCM.
    assert default["error"] == 1
