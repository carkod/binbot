from decimal import Decimal
import types
from contextlib import nullcontext
from datetime import datetime, timezone
from time import time_ns
from typing import Any, cast
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pybinbot import (
    ExchangeId,
    FuturesBalance,
    ContractSpec,
    BinbotErrors,
    BotModel,
    DealType,
    EntryMode,
    ExchangeOrder,
    Fill,
    OrderBase,
    OrderBookSnapshot,
    OrderModel,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    RecoveryBotModel,
    Status,
    StopDirection,
    TimeInForce,
    TriggerPriceType,
)
from pybinbot import FuturesPosition as ExchangePosition

from tests.fixtures.contract_spec import kucoin_contract
from api.exchange_apis.kucoin.deals.base import KucoinBaseBalance
from api.exchange_apis.kucoin.futures.entry_pricing import (
    EntryLiquidityError,
    EntryPricing,
)
from api.exchange_apis.kucoin.futures.utils import (
    normalize_entry_klines,
    stop_loss_base_price,
)
from api.exchange_apis.kucoin.futures.futures_deal import KucoinPositionDeal
from api.tools.price_grid import protective_stop_price
from streaming.futures_position import FuturesPosition


_sizing_bots: dict = {}


@pytest.fixture(autouse=True)
def isolate_entry_submission(monkeypatch):
    _sizing_bots.clear()
    monkeypatch.setattr(
        "api.exchange_apis.kucoin.futures.futures_deal.submission_guard",
        lambda bot_id: nullcontext((_sizing_bots[bot_id], None)),
    )
    conditional_entry = Mock(
        side_effect=AssertionError(
            "Immediate entry must not run the conditional workflow"
        )
    )
    monkeypatch.setattr(
        "api.exchange_apis.kucoin.futures.futures_deal.ConditionalEntry",
        conditional_entry,
    )
    yield
    conditional_entry.assert_not_called()


ENTRY_SCRATCH_FIELDS = (
    "_entry_reference_price",
    "_entry_allowance_pct",
    "_entry_signal_loaded",
    "_entry_signal_context",
    "_entry_signal_indicators",
)


def entry_pricing_from(deal: Any) -> EntryPricing:
    """A real EntryPricing for one attempt, built from a test deal's fixtures."""
    pricing = EntryPricing(
        deal.active_bot,
        deal.kucoin_futures_api,
        deal.kucoin_symbol,
        deal.contract_spec,
        deal.tick_size,
        deal.controller,
    )
    for field in ENTRY_SCRATCH_FIELDS:
        if field in vars(deal):
            setattr(pricing, field, getattr(deal, field))
    return pricing


def stub_entry_pricing(
    monkeypatch, *, candidate_price: float = 10, prepared_price=None, post_only=False
) -> None:
    """base_order tests: replace entry pricing with fixed limit prices."""

    class StubEntryPricing:
        def __init__(self, *args, **kwargs) -> None:
            self.post_only = post_only

        def body_capped_entry_limit_price(self) -> float:
            return candidate_price

        def prepare_entry_limit_price(self, price: float) -> float:
            return price if prepared_price is None else prepared_price

    monkeypatch.setattr(
        "api.exchange_apis.kucoin.futures.futures_deal.EntryPricing", StubEntryPricing
    )


def make_sizing_deal(
    *,
    fiat_order_size: float = 15.0,
    stop_loss: float = 6.43252,
    multiplier: float = 10.0,
    qty_precision: int = 0,
    lot_size: float = 1,
    futures_leverage: int = 1,
) -> Any:
    deal = cast(Any, KucoinPositionDeal.__new__(KucoinPositionDeal))
    deal.active_bot = BotModel(
        pair="SIRENUSDTM",
        position=Position.short,
        fiat_order_size=fiat_order_size,
        stop_loss=stop_loss,
        futures_leverage=futures_leverage,
    )
    _sizing_bots[deal.active_bot.id] = deal.active_bot
    deal.symbol_info = types.SimpleNamespace(
        qty_precision=qty_precision,
        futures_leverage=1,
        price_precision=5,
    )
    deal.price_precision = 5
    deal.kucoin_symbol = "TESTUSDTM"
    deal.contract_spec = kucoin_contract(
        0.00001,
        multiplier=multiplier,
        lot_size=lot_size,
        taker_fee_rate=0.0006,
        symbol="TESTUSDTM",
    )
    deal.tick_size = 0.00001
    deal.kucoin_futures_api = types.SimpleNamespace(
        DEFAULT_MULTIPLIER=1,
        DEFAULT_LEVERAGE=1,
    )
    deal.controller = types.SimpleNamespace(save=lambda bot: bot)
    deal._entry_reference_price = 100.0
    deal._entry_allowance_pct = 1.5
    deal._entry_signal_loaded = False
    deal._entry_signal_context = None
    deal._entry_signal_indicators = None
    return deal


def exchange_order(
    order_id: str,
    *,
    size: float,
    filled_size: float = 0,
    avg_price: float = 0,
    done: bool = False,
    side: OrderSide = OrderSide.buy,
    order_type: str = "limit",
) -> ExchangeOrder:
    """An order as pybinbot reads it back from KuCoin: "done" is FILLED only
    when every contract filled, otherwise CANCELED."""
    if not done:
        status = OrderStatus.NEW
    elif 0 < size <= filled_size:
        status = OrderStatus.FILLED
    else:
        status = OrderStatus.CANCELED
    return ExchangeOrder(
        order_id=order_id,
        symbol="TESTUSDTM",
        side=side,
        order_type=order_type,
        status=status,
        size=size,
        filled_size=filled_size,
        avg_price=avg_price,
        exchange_status="done" if done else "open",
        is_active=not done,
    )


def live_position(contracts: float, *, symbol: str = "TESTUSDTM") -> ExchangePosition:
    """An open position; a negative quantity is a short."""
    return ExchangePosition(
        symbol=symbol,
        side=Position.short if contracts < 0 else Position.long,
        quantity=abs(contracts),
        entry_price=100,
    )


def test_calculate_contracts_treats_fiat_order_size_as_initial_margin():
    """
    Margin-spend interpretation: contracts = balance × leverage / (price × mult).
    15 × 1 / (0.93269 × 10) = 1.607 → floored to 1.
    """
    deal = make_sizing_deal()

    assert deal.calculate_contracts(balance=15, price=0.93269) == 1


@pytest.mark.parametrize("futures_leverage", [1, 2, 3, 4, 5])
def test_contract_sizing_and_margin_use_bot_leverage_over_symbol(futures_leverage):
    """
    Bot leverage controls notional and initial margin, even when the symbol
    has a different setting. Conversion to margin inverts contract sizing.
    """
    deal = make_sizing_deal(multiplier=1, futures_leverage=futures_leverage)
    deal.symbol_info.futures_leverage = 2

    contracts = deal.calculate_contracts(balance=20, price=10)
    assert contracts == 2 * futures_leverage
    assert deal.contracts_to_fiat_order_size(contracts, price=10) == 20
    notional = contracts * 10
    assert deal.required_margin_for_contracts(contracts, price=10) == pytest.approx(
        20 + 2 * notional * 0.0006
    )
    affordable = deal.max_contracts_for_margin(20, price=10)
    assert deal.required_margin_for_contracts(affordable, price=10) <= 20
    assert deal.required_margin_for_contracts(affordable + 1, price=10) > 20


def test_constructor_reuses_injected_exchange_dependencies(monkeypatch):

    def base_balance_init(self):
        self.config = types.SimpleNamespace(
            kucoin_key="key",
            kucoin_secret="secret",
            kucoin_passphrase="passphrase",
        )
        self.autotrade_settings = types.SimpleNamespace(fiat="USDT")
        self.fiat = "USDT"

    class DummyFuturesApi:
        def __init__(self, *args, **kwargs):
            pass

        def get_contract_spec(self, symbol):
            return ContractSpec(
                symbol=symbol,
                settle_currency="USDT",
                multiplier=1,
                lot_size=1,
                min_size=1,
                tick_size=0.05,
            )

    class DummySymbolsCrud:
        def get_symbol(self, symbol):
            return types.SimpleNamespace(
                symbol=symbol,
                futures_leverage=1,
                price_precision=4,
                qty_precision=0,
            )

    class DummyBotCrud:
        pass

    monkeypatch.setattr(KucoinBaseBalance, "__init__", base_balance_init)
    monkeypatch.setattr(
        "api.exchange_apis.futures_exchange.KucoinFutures",
        DummyFuturesApi,
    )
    monkeypatch.setattr(
        "api.exchange_apis.kucoin.futures.protective_orders.SymbolsCrud",
        DummySymbolsCrud,
    )
    monkeypatch.setattr(
        "api.exchange_apis.kucoin.futures.protective_orders.BotTableCrud",
        DummyBotCrud,
    )
    bot = BotModel(pair="SIRENUSDTM", position=Position.short, futures_leverage=5)
    futures_api = DummyFuturesApi()
    symbols_crud = DummySymbolsCrud()
    controller = DummyBotCrud()

    deal = KucoinPositionDeal(
        bot=bot,
        kucoin_futures_api=cast(Any, futures_api),
        symbols_crud=cast(Any, symbols_crud),
        controller=cast(Any, controller),
        interval_ms=900_000,
    )

    assert deal.kucoin_futures_api is futures_api
    assert deal.symbols_crud is symbols_crud
    assert deal.controller is controller
    assert deal.interval_ms == 900_000
    # The live contract's tick is the price grid, not the stored decimal count.
    assert deal.tick_size == 0.05


def test_contracts_to_fiat_order_size_inverts_margin_sizing():
    """One contract uses 9.3269 USDT of initial margin at this price."""
    deal = make_sizing_deal()

    assert deal.contracts_to_fiat_order_size(contracts=1, price=0.93269) == 9.3269


def test_calculate_contracts_returns_zero_when_margin_is_below_one_contract():
    deal = make_sizing_deal(fiat_order_size=0.5)

    assert deal.calculate_contracts(balance=0.5, price=0.93269) == 0


@pytest.mark.parametrize("balance, expected", [(9, 0), (10, 5), (19, 5), (20, 10)])
def test_contract_sizing_rounds_down_to_complete_exchange_lots(balance, expected):
    deal = make_sizing_deal(multiplier=1, lot_size=5)

    assert deal.calculate_contracts(balance=balance, price=2) == expected


@pytest.mark.parametrize("lot_size", [3, 5, 10])
def test_affordable_contracts_are_complete_lots_within_margin(lot_size):
    deal = make_sizing_deal(multiplier=1, lot_size=lot_size)

    contracts = deal.max_contracts_for_margin(39, price=2)

    assert contracts > 0
    assert contracts % lot_size == 0
    assert deal.required_margin_for_contracts(contracts, price=2) <= 39
    assert deal.required_margin_for_contracts(contracts + lot_size, price=2) > 39


def make_planned_sizing_deal(
    position: Position, *, lot_size: float = 1, entry_mode=EntryMode.immediate
) -> Any:
    """Planned at 100 with a 2% budgeted stop: 20 USDT at 1x risks 0.40 USDT."""
    deal = make_sizing_deal(
        fiat_order_size=20, stop_loss=2, multiplier=0.01, lot_size=lot_size
    )
    deal.active_bot.position = position
    deal.active_bot.entry_price = 100
    deal.active_bot.entry_mode = entry_mode
    return deal


@pytest.mark.parametrize(
    "position, limit", [(Position.long, 101.5), (Position.short, 98.5)]
)
def test_worse_limit_buys_fewer_contracts_to_keep_the_stop_loss_budget(position, limit):
    """The stop stays at 98 (102 for a short), so each contract loses 3.5, not 2."""
    deal = make_planned_sizing_deal(position)

    contracts = deal.size_entry_contracts(available_balance=1000, price=limit)

    assert deal.calculate_contracts(20, limit) == (19 if limit > 100 else 20)
    assert contracts == 11
    assert contracts * 3.5 * 0.01 <= 20 * 0.02 < (contracts + 1) * 3.5 * 0.01
    assert "stop-loss budget" in deal.active_bot.logs[-1]


@pytest.mark.parametrize(
    "position, limit",
    [(Position.long, 100), (Position.long, 99), (Position.short, 100.5)],
)
def test_planned_or_better_limit_keeps_the_margin_sized_contracts(position, limit):
    deal = make_planned_sizing_deal(position)

    assert deal.max_contracts_for_stop_risk(limit) is None
    assert deal.size_entry_contracts(1000, limit) == deal.calculate_contracts(20, limit)


def test_unplanned_and_conditional_entries_have_no_stop_loss_budget_cap():
    conditional = make_planned_sizing_deal(
        Position.long, entry_mode=EntryMode.conditional_limit
    )
    unplanned = make_planned_sizing_deal(Position.long)
    unplanned.active_bot.entry_price = None

    assert conditional.max_contracts_for_stop_risk(101.5) is None
    assert unplanned.max_contracts_for_stop_risk(101.5) is None


def test_entry_is_rejected_when_one_lot_exceeds_the_stop_loss_budget():
    """One 15-contract lot loses 0.525 at the stop against a 0.40 budget."""
    deal = make_planned_sizing_deal(Position.long, lot_size=15)

    with pytest.raises(BinbotErrors, match="stop-loss budget"):
        deal.size_entry_contracts(available_balance=1000, price=101.5)


@pytest.mark.parametrize(
    "futures_available, spot_balances, expected",
    [
        (25, {}, 25),
        (0, {}, 0),
        (0, {"main": {"USDT": "0"}, "trade": {"USDT": "0"}}, 0),
        (0, {"main": {"USDT": "12"}}, 12),
        (0, {"main": {"USDT": "0"}, "trade": {"USDT": "8"}}, 8),
    ],
)
def test_available_balance_handles_empty_accounts(
    monkeypatch, futures_available, spot_balances, expected
):
    deal = make_sizing_deal()
    deal.fiat = "USDT"
    deal.compute_balance = Mock(return_value=(spot_balances, 0, 0))
    deal.kucoin_futures_api.exchange_id = ExchangeId.KUCOIN
    deal.kucoin_futures_api.get_balance = Mock(
        return_value=FuturesBalance(
            currency="USDT", available=futures_available, equity=futures_available
        )
    )

    assert deal.compute_available_balance() == expected
    deal.kucoin_futures_api.get_balance.assert_called_once_with("USDT")
    if futures_available > 0:
        deal.compute_balance.assert_not_called()


def test_only_kucoin_falls_back_to_its_spot_accounts():
    """Hyperliquid's unified account already holds every idle USDC."""
    deal = make_sizing_deal()
    deal.fiat = "USDC"
    deal.compute_balance = Mock(return_value=({"main": {"USDC": "12"}}, 0, 0))
    deal.kucoin_futures_api.exchange_id = ExchangeId.HYPERLIQUID
    deal.kucoin_futures_api.get_balance = Mock(
        return_value=FuturesBalance(currency="USDC", available=0, equity=0)
    )

    assert deal.compute_available_balance() == 0
    deal.compute_balance.assert_not_called()


def test_notional_stays_within_thirty_at_autotrade_default_and_two_x_leverage():
    """
    Product invariant: with the autotrade default fiat_order_size of 15 USDT
    and a per-bot futures_leverage of 2x, notional must not exceed 30 USDT.
    Guards against accidental drift back to a risk-budget interpretation or
    silently multiplying leverage twice.
    """
    deal = make_sizing_deal(fiat_order_size=15.0, multiplier=1.0)
    deal.active_bot.futures_leverage = 2

    contracts = deal.calculate_contracts(balance=15.0, price=1.0)
    notional = deal.notional_for_contracts(contracts, price=1.0)

    assert notional <= 30.0


def test_required_margin_uses_position_notional_and_leverage():
    deal = make_sizing_deal(multiplier=10)

    assert deal.required_margin_for_contracts(contracts=100, price=10) == 10012


def attach_order_book(
    deal,
    *,
    bids: list[list[float]],
    asks: list[list[float]],
    age_ms: int = 0,
) -> None:
    def get_order_book(symbol: str, depth: int = 20) -> OrderBookSnapshot:
        return OrderBookSnapshot(
            symbol=symbol,
            bids=[(price, contracts) for price, contracts in bids],
            asks=[(price, contracts) for price, contracts in asks],
            timestamp=time_ns() // 1_000_000 - age_ms,
        )

    deal.kucoin_futures_api = types.SimpleNamespace(get_order_book=get_order_book)
    deal.kucoin_symbol = "TESTUSDTM"


@pytest.mark.parametrize(
    "bids,asks",
    [
        ([[99.8, 100]], [[100.2, 100]]),
        ([[99.99, 1]], [[100.01, 1], [100.49, 9]]),
        ([[99.99, 1]], [[102, 1]]),
    ],
)
def test_limit_entry_accepts_wide_spread_and_thin_depth_without_bps_gate(bids, asks):
    deal = make_sizing_deal(multiplier=1)
    deal.active_bot.position = Position.long
    attach_order_book(deal, bids=bids, asks=asks)
    assert entry_pricing_from(deal).prepare_entry_limit_price(100.5) == 100.5
    assert deal.active_bot.status != Status.error
    assert not any("slippage" in line for line in deal.active_bot.logs)


@pytest.mark.parametrize(
    "position,candidate", [(Position.long, 99.5), (Position.short, 100.5)]
)
def test_limit_entry_preserves_candle_bounded_price(position, candidate):
    deal = make_sizing_deal(multiplier=1)
    deal.active_bot.position = position
    deal._entry_allowance_pct = 0.5
    attach_order_book(deal, bids=[[97.8, 3]], asks=[[98.2, 100]])
    assert entry_pricing_from(deal).prepare_entry_limit_price(candidate) == candidate


def test_limit_entry_retries_stale_book_then_uses_fresh_snapshot(monkeypatch):
    from api.exchange_apis.kucoin.futures.liquidity import load_futures_order_book

    deal = make_sizing_deal(multiplier=1)
    attach_order_book(deal, bids=[[99.99, 100]], asks=[[100.01, 100]])
    fresh = load_futures_order_book(deal.kucoin_futures_api, deal.kucoin_symbol)
    stale = fresh.model_copy(
        update={"exchange_timestamp_ms": fresh.received_timestamp_ms - 21000}
    )
    loader = Mock(side_effect=[stale, TimeoutError("transient timeout"), fresh])
    sleeper = Mock()
    monkeypatch.setattr(
        "api.exchange_apis.kucoin.futures.entry_pricing.load_futures_order_book", loader
    )
    monkeypatch.setattr("api.exchange_apis.kucoin.futures.entry_pricing.sleep", sleeper)
    assert entry_pricing_from(deal).prepare_entry_limit_price(100) == 100
    assert loader.call_count == 3
    assert sleeper.call_count == 2


def test_limit_entry_stops_after_three_failed_book_reads(monkeypatch):
    deal = make_sizing_deal(multiplier=1)
    loader = Mock(side_effect=TimeoutError("timeout"))
    monkeypatch.setattr(
        "api.exchange_apis.kucoin.futures.entry_pricing.load_futures_order_book", loader
    )
    monkeypatch.setattr(
        "api.exchange_apis.kucoin.futures.entry_pricing.sleep", lambda _: None
    )
    with pytest.raises(BinbotErrors, match="after 3 attempts"):
        entry_pricing_from(deal).prepare_entry_limit_price(100)
    assert loader.call_count == 3
    assert deal.active_bot.status == Status.error
    assert deal.active_bot.orders == []


def test_base_order_downsizes_when_margin_size_exceeds_available_balance(monkeypatch):
    class DummyFuturesApi:
        DEFAULT_MULTIPLIER = 1
        DEFAULT_LEVERAGE = 1

        def __init__(self):
            self.sell_calls: list[dict[str, float]] = []

        def place_futures_limit_order(self, *, symbol, size, leverage, price, **kwargs):
            qty = size
            entry_limit_price = price
            self.sell_calls.append(
                {
                    "qty": qty,
                    "entry_limit_price": entry_limit_price,
                }
            )
            return OrderBase(
                order_id="base-order-1",
                order_type="limit",
                pair=symbol,
                timestamp=1775008219262,
                order_side="sell",
                qty=qty,
                price=10,
                status=OrderStatus.FILLED,
                time_in_force="GTC",
                deal_type=DealType.base_order,
            )

        def get_position(self, symbol):
            return live_position(-9)

        def get_mark_price(self, symbol):
            return 10

        def get_order(self, symbol, order_id=None, client_oid=None):
            # Fill confirmation belongs to streaming after base_order() returns.
            return exchange_order(
                "base-order-1",
                size=9,
                filled_size=9,
                avg_price=10,
                done=True,
                side=OrderSide.sell,
            )

    # margin_sized at 1x: 1500 / (10*10) = 15 contracts (notional 1500, margin 1500).
    # affordable: per-contract margin (100*1 + 2*100*0.0006) = 100.12 → floor(1000/100.12) = 9.
    # min(15, 9) = 9, downsized from 15 to 9.
    deal = make_sizing_deal(fiat_order_size=1500, stop_loss=1, multiplier=10)
    recovery_id = uuid4()
    deal.active_bot.recovery_mode_id = recovery_id
    deal.active_bot.recovery_params = RecoveryBotModel(
        id=recovery_id,
        reversal_path="recovery",
        source_contracts=20,
        source_loss_fiat=4,
        stop_loss_pct=3,
        created_at=1,
        updated_at=1,
    )
    deal.active_bot.fiat = "USDT"
    deal.fiat = "USDT"
    deal.kucoin_symbol = "TESTUSDTM"
    deal.kucoin_futures_api = DummyFuturesApi()
    deal.controller = types.SimpleNamespace(
        update_logs=lambda **kwargs: None,
        save=lambda bot: bot,
    )
    deal.compute_available_balance = lambda: 1000
    stub_entry_pricing(monkeypatch)

    opened_bot = KucoinPositionDeal.base_order(deal)

    assert deal.kucoin_futures_api.sell_calls == [{"qty": 9, "entry_limit_price": 10}]
    assert opened_bot.deal.base_order_size == 9
    assert opened_bot.deal.opening_qty == 0
    assert opened_bot.status == Status.pending
    assert any("Futures order downsized from 15 to 9" in log for log in opened_bot.logs)
    assert any("underpowered_recovery" in log for log in opened_bot.logs)


def test_limit_entry_keeps_margin_sized_quantity_and_rechecks_required_margin(
    monkeypatch,
):
    order = OrderBase(
        order_id="liquidity-sized-entry",
        order_type="limit",
        pair="TESTUSDTM",
        timestamp=1775008219262,
        order_side="buy",
        qty=10,
        price=10,
        status=OrderStatus.NEW,
        time_in_force="GTC",
        deal_type=DealType.base_order,
    )
    futures_api = types.SimpleNamespace(
        DEFAULT_MULTIPLIER=1,
        DEFAULT_LEVERAGE=1,
        place_futures_limit_order=Mock(return_value=order),
        get_mark_price=Mock(return_value=10),
        get_order=Mock(
            return_value=exchange_order(
                "liquidity-sized-entry", size=10, filled_size=4, avg_price=10
            )
        ),
    )
    deal = make_sizing_deal(fiat_order_size=100, multiplier=1)
    deal.active_bot.position = Position.long
    deal.active_bot.fiat = "USDT"
    deal.fiat = "USDT"
    deal.kucoin_symbol = "TESTUSDTM"
    deal.kucoin_futures_api = futures_api
    deal.controller = types.SimpleNamespace(
        update_logs=lambda **kwargs: None,
        save=lambda bot: bot,
    )
    deal.compute_available_balance = lambda: 1_000
    stub_entry_pricing(monkeypatch)
    deal.max_contracts_for_margin = lambda available_balance, price: 10
    margin_checks: list[tuple[float, float]] = []
    required_margin_for_contracts = deal.required_margin_for_contracts

    def record_required_margin(contracts: float, price: float) -> float:
        margin_checks.append((contracts, price))
        return required_margin_for_contracts(contracts, price)

    deal.required_margin_for_contracts = record_required_margin

    opened_bot = KucoinPositionDeal.base_order(deal)

    assert margin_checks == [(10, 10)]
    request = futures_api.place_futures_limit_order.call_args.kwargs
    assert request["size"] == 10
    assert request["price"] == 10
    assert request["leverage"] == 1
    assert opened_bot.deal.base_order_size == 10
    assert opened_bot.status == Status.pending
    futures_api.get_order.assert_not_called()


def test_sustained_top_gainer_base_order_is_submitted_post_only(monkeypatch):
    order = OrderBase(
        order_id="sustained-maker-entry",
        order_type="limit",
        pair="TESTUSDTM",
        timestamp=1775008219262,
        order_side="buy",
        qty=0,
        price=10,
        status=OrderStatus.NEW,
        time_in_force="GTC",
        deal_type=DealType.base_order,
    )
    futures_api = types.SimpleNamespace(
        DEFAULT_MULTIPLIER=1,
        DEFAULT_LEVERAGE=1,
        place_futures_limit_order=Mock(return_value=order),
        get_mark_price=Mock(return_value=10),
        get_order=Mock(return_value=exchange_order("sustained-maker-entry", size=1)),
    )
    deal = make_sizing_deal(fiat_order_size=10, multiplier=1)
    deal.active_bot.position = Position.long
    deal.active_bot.fiat = "USDT"
    deal.fiat = "USDT"
    deal.kucoin_symbol = "TESTUSDTM"
    deal.kucoin_futures_api = futures_api
    deal.controller = types.SimpleNamespace(
        update_logs=lambda **kwargs: None,
        save=lambda bot: bot,
    )
    deal.compute_available_balance = lambda: 100
    stub_entry_pricing(monkeypatch, post_only=True)

    KucoinPositionDeal.base_order(deal)

    request = futures_api.place_futures_limit_order.call_args.kwargs
    assert request["size"] == 1
    assert request["price"] == 10
    assert request["post_only"] is True
    assert request["time_in_force"] == TimeInForce.gtc
    assert request["reduce_only"] is False


def test_base_order_defers_partial_fill_and_cancellation_to_lifecycle(monkeypatch):
    entry_order = OrderBase(
        order_id="partial-entry",
        order_type="limit",
        pair="TESTUSDTM",
        timestamp=1775008219262,
        order_side="buy",
        qty=5000,
        price=10,
        status=OrderStatus.NEW,
        time_in_force="GTC",
        deal_type=DealType.base_order,
    )
    get_order = Mock(
        side_effect=[
            exchange_order("partial-entry", size=5000, filled_size=1800, avg_price=10),
            exchange_order(
                "partial-entry",
                size=5000,
                filled_size=4522,
                avg_price=10.1,
                done=True,
            ),
            exchange_order(
                "partial-entry",
                size=5000,
                filled_size=4522,
                avg_price=10.1,
                done=True,
            ),
        ]
    )
    futures_api = types.SimpleNamespace(
        place_futures_limit_order=Mock(return_value=entry_order),
        get_mark_price=Mock(return_value=10),
        get_order=get_order,
        cancel_order=Mock(),
    )
    deal = make_sizing_deal(fiat_order_size=5000, multiplier=1)
    deal.active_bot.position = Position.long
    deal.active_bot.fiat = "USDT"
    deal.fiat = "USDT"
    deal.kucoin_symbol = "TESTUSDTM"
    deal.kucoin_futures_api = futures_api
    deal.calculate_contracts = lambda balance, price: 5000
    deal.compute_available_balance = lambda: 100_000
    stub_entry_pricing(monkeypatch)
    deal.max_contracts_for_margin = lambda available_balance, price: 5000
    deal.required_margin_for_contracts = lambda contracts, price: contracts
    deal.notional_for_contracts = lambda contracts, price: contracts * price
    saved: list[BotModel] = []
    deal.controller = types.SimpleNamespace(
        update_logs=lambda **kwargs: None,
        save=lambda bot: saved.append(bot),
    )

    opened_bot = KucoinPositionDeal.base_order(deal)

    futures_api.get_order.assert_not_called()
    futures_api.cancel_order.assert_not_called()
    assert opened_bot.status == Status.pending
    assert saved and saved[0].deal.entry_client_oid is not None


def test_base_order_affordability_check_uses_final_limit_price(monkeypatch):
    """Recheck affordability after tick rounding or strategy price adjustments."""
    order = OrderBase(
        order_id="tightened-price-entry",
        order_type="limit",
        pair="TESTUSDTM",
        timestamp=1775008219262,
        order_side="sell",
        qty=1,
        price=20,
        status=OrderStatus.NEW,
        time_in_force="GTC",
        deal_type=DealType.base_order,
    )
    futures_api = types.SimpleNamespace(
        DEFAULT_MULTIPLIER=1,
        DEFAULT_LEVERAGE=1,
        place_futures_limit_order=Mock(return_value=order),
    )
    deal = make_sizing_deal(fiat_order_size=100, multiplier=1)
    deal.active_bot.position = Position.short
    deal.active_bot.fiat = "USDT"
    deal.fiat = "USDT"
    deal.kucoin_symbol = "TESTUSDTM"
    deal.kucoin_futures_api = futures_api
    deal.controller = types.SimpleNamespace(
        update_logs=lambda **kwargs: None,
        save=lambda bot: bot,
    )
    deal.compute_available_balance = lambda: 15
    # Simulates the gate tightening a short's price up from the affordable
    # candidate (10) to the book's worst_fill_price (20).
    stub_entry_pricing(monkeypatch, prepared_price=20)
    deal.max_contracts_for_margin = lambda available_balance, price: 10

    with pytest.raises(BinbotErrors, match="Required futures margin"):
        KucoinPositionDeal.base_order(deal)

    futures_api.place_futures_limit_order.assert_not_called()


@pytest.mark.parametrize("fill_source", ["lookup", "empty-lookups", "failed-lookups"])
def test_close_all_blends_partial_ioc_fill_with_market_fallback(fill_source):
    """
    A partial IOC fill plus a market-fallback residual must be recorded as
    two fills and blended into a weighted-average close price/qty -- not
    reported (and PnL'd) as if the entire position closed at only the last
    order's price.
    """

    class DummyFuturesApi:
        DEFAULT_MULTIPLIER = 1
        DEFAULT_LEVERAGE = 1

        def __init__(self):
            self.place_calls: list[dict] = []

        def get_position(self, symbol):
            return live_position(10)

        # Best bid 100.01 → the IOC crosses one tick lower at 100.0.
        def get_order_book(self, symbol, depth=20):
            return OrderBookSnapshot(
                symbol=symbol,
                bids=[(100.01, 50)],
                asks=[(100.02, 50)],
                timestamp=time_ns() // 1_000_000,
            )

        def place_futures_limit_order(self, **kwargs):
            return self._place(kwargs, is_limit=True)

        def place_futures_market_order(self, **kwargs):
            return self._place(kwargs, is_limit=False)

        def _place(self, kwargs, *, is_limit):
            self.place_calls.append(kwargs | {"is_limit": is_limit})
            order_id = f"order-{len(self.place_calls)}"
            return OrderBase(
                order_id=order_id,
                order_type="limit" if is_limit else "market",
                pair=kwargs["symbol"],
                timestamp=1775008219262,
                order_side="sell",
                requested_qty=kwargs["size"],
                qty=6 if is_limit else 4,
                price=100 if is_limit else 99,
                status=OrderStatus.CANCELED if is_limit else OrderStatus.FILLED,
                time_in_force="IOC" if is_limit else "GTC",
                deal_type=DealType.panic_close,
            )

        def get_order(self, symbol, order_id=None, client_oid=None):
            if fill_source == "failed-lookups":
                raise TimeoutError("order details unavailable")
            if fill_source == "empty-lookups":
                return exchange_order(order_id, size=10, done=True, side=OrderSide.sell)
            if order_id == "order-1":
                return exchange_order(
                    order_id,
                    size=10,
                    filled_size=6,
                    avg_price=100.0,
                    done=True,
                    side=OrderSide.sell,
                )
            return exchange_order(
                order_id,
                size=4,
                filled_size=4,
                avg_price=99.0,
                done=True,
                side=OrderSide.sell,
                order_type="market",
            )

        def list_fills(self, symbol, order_id=None, *, start_at=None, end_at=None):
            if fill_source == "failed-lookups":
                raise TimeoutError("fill history unavailable")
            return []

    deal = make_sizing_deal(multiplier=1)
    deal.active_bot.position = Position.long
    deal.kucoin_symbol = "TESTUSDTM"
    deal.kucoin_futures_api = DummyFuturesApi()
    deal.CLOSE_ALL_FILL_CHECK_SLEEP_S = 0
    deal.controller = types.SimpleNamespace(
        update_logs=lambda **kwargs: None,
        save=lambda bot: bot,
    )

    result = KucoinPositionDeal.close_all(deal)

    assert len(deal.kucoin_futures_api.place_calls) == 2
    assert [call["size"] for call in deal.kucoin_futures_api.place_calls] == [10, 4]
    ioc, market = deal.kucoin_futures_api.place_calls
    assert ioc["is_limit"] and not market["is_limit"]
    assert ioc["time_in_force"] == TimeInForce.ioc
    assert ioc["reduce_only"] is True
    assert ioc["side"] == market["side"] == OrderSide.sell
    assert [o.order_id for o in result.orders] == ["order-1", "order-2"]
    assert [o.qty for o in result.orders] == [6, 4]
    assert [o.status for o in result.orders] == [
        OrderStatus.CANCELED,
        OrderStatus.FILLED,
    ]
    assert [o.price for o in result.orders] == [100, 99]
    assert result.deal.closing_price == pytest.approx(99.6)
    assert result.deal.closing_qty == 10
    assert result.deal.current_position_qty == 0
    assert result.status == Status.completed


def test_close_all_falls_back_to_market_using_live_position_direction():
    class DummyFuturesApi:
        def __init__(self) -> None:
            self.place_calls: list[dict[str, Any]] = []

        def get_position(self, symbol: str) -> ExchangePosition:
            # The exchange reports a long even though the deliberately stale
            # bot record below says short.
            return live_position(5)

        def get_order_book(self, symbol: str, depth: int = 20) -> OrderBookSnapshot:
            raise RuntimeError("book unavailable")

        def place_futures_limit_order(self, **kwargs: Any) -> OrderBase:
            raise AssertionError("No IOC leg without an order book")

        def place_futures_market_order(self, **kwargs: Any) -> OrderBase:
            self.place_calls.append(kwargs)
            return OrderBase(
                order_id="market-close",
                order_type="market",
                pair=kwargs["symbol"],
                timestamp=1775008219262,
                order_side=kwargs["side"].value,
                qty=kwargs["size"],
                price=99.0,
                status=OrderStatus.FILLED,
                time_in_force="GTC",
                deal_type=DealType.panic_close,
            )

        def get_order(
            self,
            symbol: str,
            order_id: str | None = None,
            client_oid: str | None = None,
        ) -> ExchangeOrder:
            return exchange_order(
                "market-close",
                size=5,
                filled_size=5,
                avg_price=99.0,
                done=True,
                side=OrderSide.sell,
                order_type="market",
            )

    deal = make_sizing_deal(multiplier=1)
    deal.active_bot.position = Position.short
    deal.kucoin_symbol = "TESTUSDTM"
    deal.kucoin_futures_api = DummyFuturesApi()
    deal.CLOSE_ALL_FILL_CHECK_SLEEP_S = 0
    deal.controller = types.SimpleNamespace(
        update_logs=lambda **kwargs: None,
        save=lambda bot: bot,
    )

    result = KucoinPositionDeal.close_all(deal)

    assert len(deal.kucoin_futures_api.place_calls) == 1
    placed = deal.kucoin_futures_api.place_calls[0]
    assert placed["side"] == OrderSide.sell
    assert placed["size"] == 5
    assert result.status == Status.completed
    assert result.deal.closing_price == 99.0


def test_close_all_skips_fill_history_for_never_opened_error_bot():
    list_fills = Mock()
    deal = make_sizing_deal(multiplier=1)
    deal.active_bot.status = Status.error
    deal.kucoin_symbol = "TESTUSDTM"
    deal.kucoin_futures_api = types.SimpleNamespace(
        get_position=Mock(return_value=None),
        list_fills=list_fills,
    )
    deal.controller = types.SimpleNamespace(save=lambda bot: bot)

    result = KucoinPositionDeal.close_all(deal)

    assert result.status == Status.error
    list_fills.assert_not_called()
    assert (
        "No futures position, entry order, or opening fill exists; "
        "skipping fill-history reconciliation." in result.logs[-1]
    )


def test_unfilled_base_order_logs_pending_wait_queue(monkeypatch):
    class DummyFuturesApi:
        DEFAULT_MULTIPLIER = 1
        DEFAULT_LEVERAGE = 1

        def __init__(self):
            self.buy_calls: list[dict[str, float]] = []

        def place_futures_limit_order(self, *, symbol, size, price, **kwargs):
            qty = size
            entry_limit_price = price
            self.buy_calls.append(
                {
                    "qty": qty,
                    "entry_limit_price": entry_limit_price,
                }
            )
            return OrderBase(
                order_id="pending-entry-1",
                order_type="limit",
                pair=symbol,
                timestamp=1775008219262,
                order_side="buy",
                qty=0,
                price=entry_limit_price,
                status=OrderStatus.NEW,
                time_in_force="GTC",
                deal_type=DealType.base_order,
            )

        def get_mark_price(self, symbol):
            return 10

        def get_order(self, symbol, order_id=None, client_oid=None):
            return exchange_order("pending-entry-1", size=1)

    logged: list[str] = []
    saved: list[BotModel] = []
    deal = make_sizing_deal(fiat_order_size=10, multiplier=1)
    deal.active_bot.position = Position.long
    deal.active_bot.fiat = "USDT"
    deal.fiat = "USDT"
    deal.kucoin_symbol = "TESTUSDTM"
    deal.kucoin_futures_api = DummyFuturesApi()
    deal.controller = types.SimpleNamespace(
        update_logs=lambda **kwargs: logged.append(kwargs["log_message"]),
        save=lambda bot: saved.append(bot),
    )
    deal.compute_available_balance = lambda: 100
    stub_entry_pricing(monkeypatch)

    opened_bot = KucoinPositionDeal.base_order(deal)

    assert deal.kucoin_futures_api.buy_calls == [{"qty": 1, "entry_limit_price": 10}]
    assert opened_bot.status == Status.pending
    assert saved[-1] is opened_bot
    assert any("pending for up to 5 minutes awaiting fill" in log for log in logged)


def entry_klines(
    *,
    event_time: datetime,
    previous_close: float,
    current_open: float,
    candle_range: float,
    completed_count: int = 15,
) -> list[list[float]]:
    interval_ms = 15 * 60 * 1000
    current_open_ms = int(
        event_time.replace(minute=0, second=0, microsecond=0).timestamp() * 1000
    )
    rows: list[list[float]] = []
    for offset in range(completed_count, 0, -1):
        open_time_ms = current_open_ms - offset * interval_ms
        rows.append(
            [
                open_time_ms,
                previous_close,
                previous_close + candle_range / 2,
                previous_close - candle_range / 2,
                previous_close,
                100,
                open_time_ms + interval_ms - 1,
            ]
        )
    rows.append(
        [
            current_open_ms,
            current_open,
            current_open,
            current_open,
            current_open,
            100,
            current_open_ms + interval_ms - 1,
        ]
    )
    return rows


def prepare_recovery_entry_deal(
    monkeypatch,
    *,
    position: Position,
    previous_close: float,
    current_open: float,
    candle_range: float,
    completed_count: int = 15,
) -> Any:
    event_time = datetime(2026, 6, 9, 23, 4, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(
        "api.exchange_apis.kucoin.futures.entry_pricing.time",
        lambda: event_time.timestamp(),
    )
    deal = make_sizing_deal(multiplier=1)
    deal.active_bot.position = position
    recovery_id = uuid4()
    deal.active_bot.recovery_mode_id = recovery_id
    deal.active_bot.recovery_params = RecoveryBotModel(
        id=recovery_id,
        reversal_path="source",
        source_contracts=0,
        source_loss_fiat=0,
        stop_loss_pct=0,
        created_at=1,
        updated_at=1,
    )
    klines = entry_klines(
        event_time=event_time,
        previous_close=previous_close,
        current_open=current_open,
        candle_range=candle_range,
        completed_count=completed_count,
    )
    deal.kucoin_symbol = "KATUSDTM"
    deal.kucoin_futures_api = types.SimpleNamespace(
        DEFAULT_MULTIPLIER=1,
        DEFAULT_LEVERAGE=1,
        get_ui_klines=lambda **kwargs: klines,
    )
    return entry_pricing_from(deal)


def test_recovery_long_entry_caps_kat_wick_with_atr_allowance(monkeypatch):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.long,
        previous_close=0.00616,
        current_open=0.00619,
        candle_range=0.000135,
    )

    limit_price = deal.body_capped_entry_limit_price()

    assert limit_price == 0.00625
    assert any("Recovery body-capped entry" in log for log in deal.active_bot.logs)
    assert any("(ATR)" in log for log in deal.active_bot.logs)


def test_recovery_short_entry_uses_lower_body_anchor(monkeypatch):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.short,
        previous_close=0.00616,
        current_open=0.00613,
        candle_range=0.00001,
    )

    limit_price = deal.body_capped_entry_limit_price()

    assert limit_price == 0.00609
    assert any("allowance=0.50%" in log for log in deal.active_bot.logs)


def test_recovery_entry_atr_allowance_is_capped_at_one_and_a_half_percent(
    monkeypatch,
):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.long,
        previous_close=0.00616,
        current_open=0.00619,
        candle_range=0.001,
    )

    limit_price = deal.body_capped_entry_limit_price()

    assert limit_price == 0.00628
    assert any("allowance=1.50%" in log for log in deal.active_bot.logs)


def test_recovery_entry_uses_fallback_allowance_without_enough_atr_data(
    monkeypatch,
):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.long,
        previous_close=0.00616,
        current_open=0.00619,
        candle_range=0.00001,
        completed_count=2,
    )

    limit_price = deal.body_capped_entry_limit_price()

    assert limit_price == 0.00623
    assert any("allowance=0.75% (fallback)" in log for log in deal.active_bot.logs)


def test_recovery_entry_rejects_activation_without_current_candle(monkeypatch):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.long,
        previous_close=0.00616,
        current_open=0.00619,
        candle_range=0.00001,
    )
    completed_only = deal.kucoin_futures_api.get_ui_klines()[:-1]
    deal.kucoin_futures_api.get_ui_klines = lambda **kwargs: completed_only

    with pytest.raises(BinbotErrors, match="Reliable current and completed candles"):
        deal.body_capped_entry_limit_price()


def test_non_recovery_entry_uses_body_capped_limit_price(monkeypatch):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.long,
        previous_close=0.00616,
        current_open=0.00619,
        candle_range=0.000135,
    )
    deal.active_bot.recovery_params = None

    limit_price = deal.body_capped_entry_limit_price()

    assert limit_price == 0.00625
    assert deal._entry_reference_price == 0.00619
    assert deal._entry_allowance_pct == pytest.approx(1.0904684975767376)
    assert any("Body-capped entry" in log for log in deal.active_bot.logs)


@pytest.mark.parametrize("position", [Position.long, Position.short])
def test_entry_limit_price_sits_on_a_tick_grid_that_is_not_a_power_of_ten(
    monkeypatch, position
):
    """A 0.05 tick has 2 decimals, but only multiples of 0.05 are valid prices."""
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=position,
        previous_close=100.03,
        current_open=100.03,
        candle_range=2.0,
    )
    deal.active_bot.recovery_params = None
    deal.contract_spec.tick_size = 0.05
    deal.tick_size = 0.05

    limit_price = deal.body_capped_entry_limit_price()

    direction = 1 if position == Position.long else -1
    raw = deal._entry_reference_price * (
        1 + direction * deal._entry_allowance_pct / 100
    )
    ticks = Decimal(str(limit_price)) / Decimal("0.05")
    assert ticks == ticks.to_integral_value()
    assert 0 <= raw - limit_price < 0.05


def test_top_gainer_failure_reversal_anchors_prompt_entry_to_current_close(
    monkeypatch,
):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.short,
        previous_close=100.0,
        current_open=99.0,
        candle_range=2.0,
    )
    deal.active_bot.name = "top_gainer_failure_reversal"

    limit_price = deal.body_capped_entry_limit_price()

    assert limit_price == 99.0
    assert deal._entry_reference_price == 99.0
    assert any(
        "Top-gainer failure-reversal prompt entry" in log
        for log in deal.active_bot.logs
    )


def test_top_gainer_failure_reversal_uses_bounded_best_bid_limit(monkeypatch):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.short,
        previous_close=100.0,
        current_open=99.0,
        candle_range=2.0,
    )
    deal.active_bot.name = "top_gainer_failure_reversal"
    candidate_limit_price = deal.body_capped_entry_limit_price()
    attach_order_book(
        deal,
        bids=[[98.99, 5], [98.98, 5]],
        asks=[[99.0, 100]],
    )

    entry_limit_price = deal.prepare_entry_limit_price(candidate_limit_price)

    assert entry_limit_price == 98.99
    assert any("Futures entry limit prepared" in log for log in deal.active_bot.logs)


def test_top_gainer_early_momentum_waits_for_half_percent_retest(monkeypatch):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.long,
        previous_close=100.0,
        current_open=101.0,
        candle_range=2.0,
    )
    deal.active_bot.name = "top_gainer_early_momentum"
    deal.active_bot.recovery_params = None

    limit_price = deal.body_capped_entry_limit_price()

    assert limit_price == 99.5
    assert deal._entry_reference_price == 100.0
    assert deal._entry_allowance_pct == 0.5
    assert any(
        "Top-gainer momentum retest entry" in log for log in deal.active_bot.logs
    )


def test_top_gainer_expected_fill_at_exact_retest_boundary_is_allowed(monkeypatch):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.long,
        previous_close=100.0,
        current_open=101.0,
        candle_range=2.0,
    )
    deal.active_bot.name = "top_gainer_early_momentum"
    deal.active_bot.recovery_params = None
    candidate_limit_price = deal.body_capped_entry_limit_price()
    attach_order_book(
        deal,
        bids=[[99.49, 100]],
        asks=[[99.5, 100]],
    )

    entry_limit_price = deal.prepare_entry_limit_price(candidate_limit_price)

    assert candidate_limit_price == 99.5
    assert entry_limit_price == 99.5


def test_top_gainer_accepts_shallow_downward_displacement_during_valid_uptrend(
    monkeypatch,
):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.long,
        previous_close=100.0,
        current_open=100.1,
        candle_range=2.0,
    )
    deal.active_bot.name = "top_gainer_early_momentum"
    deal.active_bot.recovery_params = None
    deal.body_capped_entry_limit_price()
    deal._entry_signal_loaded = True
    deal._entry_signal_context = {
        "symbol_features": {
            deal.active_bot.pair: {
                "micro_regime": "TREND_UP",
                "micro_regime_strength": 0.7,
                "micro_regime_transition": None,
            }
        }
    }
    deal._entry_signal_indicators = {"route_reason": "confirmed_top_gainer_long"}
    deal._entry_completed_candles = [
        [index, close, close + 0.1, close - 0.1, close]
        for index, close in enumerate(
            95.0 + index * 0.1 for index in range(deal.ENTRY_TREND_WINDOW)
        )
    ]
    deal._entry_current_candle = [0, 99.35, 99.42, 99.30, 99.40]
    attach_order_book(
        deal,
        bids=[[99.39, 100]],
        asks=[[99.40, 100]],
    )

    entry_limit_price = deal.prepare_entry_limit_price(99.5)

    assert entry_limit_price == 99.5
    assert not any("slippage" in line for line in deal.active_bot.logs)


def test_top_gainer_shallow_pullback_grace_never_exceeds_one_percent(monkeypatch):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.long,
        previous_close=100.0,
        current_open=100.1,
        candle_range=2.0,
    )
    deal.active_bot.name = "top_gainer_early_momentum"
    deal.active_bot.recovery_params = None
    deal.body_capped_entry_limit_price()
    deal._entry_allowance_pct = 0.95
    deal._entry_signal_loaded = True
    deal._entry_signal_context = {
        "symbol_features": {
            deal.active_bot.pair: {
                "micro_regime": "TREND_UP",
                "micro_regime_strength": 0.7,
                "micro_regime_transition": None,
            }
        }
    }
    deal._entry_signal_indicators = {"route_reason": "confirmed_top_gainer_long"}
    deal._entry_completed_candles = [
        [index, close, close + 0.1, close - 0.1, close]
        for index, close in enumerate(
            95.0 + index * 0.1 for index in range(deal.ENTRY_TREND_WINDOW)
        )
    ]
    deal._entry_current_candle = [0, 99.35, 99.42, 99.30, 99.40]

    at_cap, _, soft_limit_pct = deal._top_gainer_shallow_pullback_validation(99.0)
    beyond_cap, _, _ = deal._top_gainer_shallow_pullback_validation(98.99)

    assert at_cap
    assert soft_limit_pct == 1.0
    assert not beyond_cap


def test_sustained_top_gainer_joins_best_bid_inside_candle_band(monkeypatch):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.long,
        previous_close=100.0,
        current_open=100.1,
        candle_range=2.0,
    )
    deal.active_bot.name = "top_gainer_early_momentum"
    deal.active_bot.recovery_params = None
    provisional_limit_price = deal.body_capped_entry_limit_price()
    deal._entry_signal_loaded = True
    deal._entry_signal_context = {}
    deal._entry_signal_indicators = {"route_reason": "sustained_top_gainer_long"}
    attach_order_book(
        deal,
        bids=[[99.80, 100]],
        asks=[[100.10, 100]],
    )

    entry_limit_price = deal.prepare_entry_limit_price(provisional_limit_price)

    assert entry_limit_price == 99.8
    assert deal.post_only
    assert any(
        "Sustained top-gainer maker entry joined the current best bid" in log
        for log in deal.active_bot.logs
    )


def test_top_gainer_retest_uses_spread_when_it_exceeds_atr_component(monkeypatch):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.long,
        previous_close=100.0,
        current_open=100.1,
        candle_range=0.4,
    )
    deal.active_bot.name = "top_gainer_early_momentum"
    deal.active_bot.recovery_params = None

    provisional_limit_price = deal.body_capped_entry_limit_price()
    attach_order_book(
        deal,
        bids=[[99.95, 100]],
        asks=[[100.05, 100]],
    )

    entry_limit_price = deal.prepare_entry_limit_price(provisional_limit_price)

    assert provisional_limit_price == 99.9
    assert entry_limit_price == 99.8
    assert deal._entry_allowance_pct == pytest.approx(0.2)
    assert any(
        "ATR_component=0.10%" in log
        and "spread_component=0.20%" in log
        and "discount=0.20%" in log
        for log in deal.active_bot.logs
    )


def test_top_gainer_retest_uses_exact_tick_distance(monkeypatch):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.long,
        previous_close=100.0,
        current_open=100.1,
        candle_range=0.2,
    )
    deal.active_bot.name = "top_gainer_early_momentum"
    deal.active_bot.recovery_params = None
    deal.contract_spec.tick_size = 0.25
    deal.tick_size = 0.25

    provisional_limit_price = deal.body_capped_entry_limit_price()
    attach_order_book(
        deal,
        bids=[[99.9, 100]],
        asks=[[100.1, 100]],
    )

    entry_limit_price = deal.prepare_entry_limit_price(provisional_limit_price)

    assert entry_limit_price == 99.5
    assert deal._entry_allowance_pct == pytest.approx(0.5)
    assert any("tick_component=0.50%" in log for log in deal.active_bot.logs)


def test_top_gainer_retest_caps_high_volatility_discount(monkeypatch):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.long,
        previous_close=100.0,
        current_open=101.0,
        candle_range=8.0,
    )
    deal.active_bot.name = "top_gainer_early_momentum"
    deal.active_bot.recovery_params = None

    limit_price = deal.body_capped_entry_limit_price()

    assert limit_price == 99.0
    assert deal._top_gainer_volatility_discount_pct == 1.0


def test_top_gainer_retest_uses_cap_safe_tick_for_low_priced_contract(monkeypatch):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.long,
        previous_close=0.01682,
        current_open=0.01712,
        candle_range=0.00034,
    )
    deal.active_bot.name = "top_gainer_early_momentum"
    deal.active_bot.recovery_params = None
    deal.contract_spec.tick_size = 0.00001
    deal.tick_size = 0.00001
    provisional_limit_price = deal.body_capped_entry_limit_price()
    attach_order_book(
        deal,
        bids=[[0.01664, 100]],
        asks=[[0.01682, 100]],
    )

    entry_limit_price = deal.prepare_entry_limit_price(provisional_limit_price)

    assert provisional_limit_price == 0.01673
    assert entry_limit_price == 0.01666
    assert deal._entry_allowance_pct == pytest.approx(0.9512485136741997)
    assert deal.active_bot.status != Status.error


def test_top_gainer_retest_rejects_when_minimum_ticks_cannot_fit_within_cap(
    monkeypatch,
):
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.long,
        previous_close=100.0,
        current_open=100.1,
        candle_range=0.2,
    )
    deal.active_bot.name = "top_gainer_early_momentum"
    deal.active_bot.recovery_params = None
    deal.contract_spec.tick_size = 2.0
    deal.tick_size = 2.0
    provisional_limit_price = deal.body_capped_entry_limit_price()
    saved: list[BotModel] = []
    deal.controller = types.SimpleNamespace(save=lambda bot: saved.append(bot))
    attach_order_book(
        deal,
        bids=[[98.0, 100]],
        asks=[[100.0, 100]],
    )

    with pytest.raises(BinbotErrors, match="tick-size quantization"):
        deal.prepare_entry_limit_price(provisional_limit_price)

    assert deal.active_bot.status == Status.error
    assert saved == [deal.active_bot]


def test_top_gainer_places_exchange_native_emergency_backstop():
    deal = make_sizing_deal(multiplier=1)
    deal.active_bot.name = "top_gainer_early_momentum"
    deal.active_bot.position = Position.long
    deal.active_bot.deal.opening_price = 100.0
    deal.active_bot.deal.opening_qty = 3
    deal.active_bot.deal.stop_loss_price = 98.0
    deal.kucoin_symbol = "SIRENUSDTM"
    stop_order = OrderModel(
        order_id="top-mover-backstop",
        order_type=OrderType.market,
        pair="SIRENUSDTM",
        timestamp=1,
        order_side="sell",
        qty=3,
        price=0,
        status=OrderStatus.NEW,
        time_in_force="GTC",
        deal_type=DealType.stop_loss,
    )
    place_order = Mock(return_value=stop_order)
    deal.kucoin_futures_api = types.SimpleNamespace(
        list_protective_orders=Mock(return_value=[]),
        place_futures_stop_limit_order=place_order,
    )
    deal.controller = types.SimpleNamespace(update_logs=Mock(), save=Mock())

    deal.place_stop_loss()

    # A stop-limit order is reduce-only by the FuturesExchange contract.
    place_order.assert_called_once()
    request = place_order.call_args.kwargs
    assert request["side"] == OrderSide.sell
    assert request["stop"] == StopDirection.down
    assert request["stop_price_type"] == TriggerPriceType.trade_price
    assert request["size"] == 3
    assert request["stop_price"] == 98
    # Long stop 98 on a 0.00001 tick: the sell limit rests 0.5% lower.
    assert request["price"] == 97.51
    assert request["price"] < 98
    assert (
        request["client_oid"] == deal.active_bot.deal.conditional_close_order.client_oid
    )
    assert deal.active_bot.deal.stop_loss_price == 98.0
    assert deal.active_bot.orders[-1].order_id == "top-mover-backstop"


def test_entry_klines_normalizes_kucoin_dashboard_ohlc_order():
    dashboard_candle = [
        1_800_000_000_000,
        "100",
        "105",
        "106",
        "99",
        "1000",
        "5000",
    ]

    normalized = normalize_entry_klines([dashboard_candle])

    assert normalized == [
        [
            1_800_000_000_000,
            "100",
            "106",
            "99",
            "105",
            "1000",
            "5000",
        ]
    ]


def test_unfilled_capped_base_order_uses_pending_entry_ttl_not_legacy_age_expiry():
    position = cast(Any, FuturesPosition.__new__(FuturesPosition))
    order = OrderModel(
        order_id="capped-entry",
        order_type="limit",
        pair="KATUSDTM",
        timestamp=1,
        order_side="buy",
        qty=150,
        price=0.00625,
        status=OrderStatus.NEW,
        time_in_force="GTC",
        deal_type=DealType.base_order,
    )
    bot = types.SimpleNamespace(
        name="another_strategy",
        entry_mode="immediate",
        status=Status.pending,
        deal=types.SimpleNamespace(opening_price=0, opening_timestamp=0),
    )
    position.execution = types.SimpleNamespace(active_bot=bot)

    assert position.should_expire_order_by_age(order) is False
    assert (
        position.is_pending_base_entry_expired(order, now_ms=5 * 60 * 1000 + 2) is True
    )


@pytest.mark.parametrize("interval_minutes", [5, 15, 60])
def test_top_gainer_retest_entry_waits_one_configured_candle(interval_minutes):
    position = cast(Any, FuturesPosition.__new__(FuturesPosition))
    order = OrderModel(
        order_id="top-gainer-retest-entry",
        order_type="limit",
        pair="KATUSDTM",
        timestamp=1,
        order_side="buy",
        qty=150,
        price=0.00625,
        status=OrderStatus.NEW,
        time_in_force="GTC",
        deal_type=DealType.base_order,
    )
    position.execution = types.SimpleNamespace(
        active_bot=BotModel(
            pair="KATUSDTM",
            name="top_gainer_early_momentum",
            status=Status.pending,
        )
    )
    interval_ms = interval_minutes * 60 * 1000
    position.base_streaming = types.SimpleNamespace(
        interval=types.SimpleNamespace(get_ms=lambda: interval_ms)
    )

    assert position.is_pending_base_entry_expired(order, now_ms=interval_ms) is False
    assert position.is_pending_base_entry_expired(order, now_ms=interval_ms + 2) is True


def test_top_gainer_failure_reversal_pending_entry_expires_after_two_minutes():
    position = cast(Any, FuturesPosition.__new__(FuturesPosition))
    order = OrderModel(
        order_id="top-gainer-failure-reversal-entry",
        order_type="limit",
        pair="ONUSDTM",
        timestamp=1,
        order_side="sell",
        qty=150,
        price=0.173,
        status=OrderStatus.NEW,
        time_in_force="GTC",
        deal_type=DealType.base_order,
    )
    position.execution = types.SimpleNamespace(
        active_bot=BotModel(
            pair="ONUSDTM",
            name="top_gainer_failure_reversal",
            position=Position.short,
            status=Status.pending,
        )
    )

    assert position.is_pending_base_entry_expired(order, now_ms=120_001) is False
    assert position.is_pending_base_entry_expired(order, now_ms=120_002) is True


def test_top_gainer_short_delayed_fill_starts_holding_clock_at_fill(
    monkeypatch,
):
    fill_time = datetime(2026, 8, 6, 12, 0, tzinfo=timezone.utc)
    observation_time = datetime(2026, 8, 6, 15, 0, tzinfo=timezone.utc)
    fill_timestamp_ms = int(fill_time.timestamp() * 1000)
    monkeypatch.setattr(
        "streaming.futures_position.datetime",
        types.SimpleNamespace(now=lambda: observation_time),
    )
    position = cast(Any, FuturesPosition.__new__(FuturesPosition))
    execution = cast(Any, KucoinPositionDeal.__new__(KucoinPositionDeal))
    execution.active_bot = BotModel(
        pair="KATUSDTM",
        name="top_gainer_short",
        status=Status.pending,
    )
    position.execution = execution
    execution.kucoin_symbol = "KATUSDTM"
    symbol_fills = [
        Fill(
            order_id="another-order",
            trade_id="another-trade",
            symbol="KATUSDTM",
            side=OrderSide.sell,
            size=150,
            price=0.00625,
            time=int(observation_time.timestamp() * 1000),
        ),
        Fill(
            order_id="filled-top-gainer-short-entry",
            trade_id="entry-trade",
            symbol="KATUSDTM",
            side=OrderSide.sell,
            size=150,
            price=0.00625,
            time=fill_timestamp_ms,
        ),
    ]
    list_fills = Mock(
        side_effect=lambda symbol, order_id=None, **kwargs: [
            fill for fill in symbol_fills if fill.order_id == order_id
        ]
    )
    execution.kucoin_futures_api = types.SimpleNamespace(list_fills=list_fills)
    execution.open_deal = lambda: execution.active_bot
    order = OrderModel(
        order_id="filled-top-gainer-short-entry",
        order_type="limit",
        pair="KATUSDTM",
        timestamp=1,
        order_side="buy",
        qty=150,
        price=0.00625,
        status=OrderStatus.FILLED,
        time_in_force="GTC",
        deal_type=DealType.base_order,
    )

    position._activate_filled_base_order(order)

    list_fills.assert_called_once_with("KATUSDTM", "filled-top-gainer-short-entry")
    assert execution.active_bot.deal.opening_timestamp == fill_timestamp_ms


@pytest.mark.parametrize(
    "deal_type",
    [
        DealType.algorithmic_close,
        DealType.conversion,
        DealType.margin_short,
    ],
)
def test_non_protective_futures_orders_remain_subject_to_age_expiry(deal_type):
    position = cast(Any, FuturesPosition.__new__(FuturesPosition))
    order = OrderModel(
        order_id="non-protective-order",
        order_type="limit",
        pair="KATUSDTM",
        timestamp=1,
        order_side="sell",
        qty=150,
        price=0.00625,
        status=OrderStatus.NEW,
        time_in_force="GTC",
        deal_type=deal_type,
    )

    assert position.should_expire_order_by_age(order) is True


@pytest.mark.parametrize("short", [False, True])
def test_market_only_close_skips_ioc_and_market_closes_whole_live_position(short):
    deal = make_sizing_deal(multiplier=1)
    deal.active_bot.status = Status.active
    deal.active_bot.position = Position.short if short else Position.long
    deal.kucoin_symbol = deal.active_bot.pair
    deal.CLOSE_ALL_FILL_CHECK_SLEEP_S = 0
    side = OrderSide.buy if short else OrderSide.sell
    order = OrderBase(
        order_id="chop-market-exit",
        order_type="market",
        pair=deal.kucoin_symbol,
        timestamp=1775008219262,
        order_side=side.value.lower(),
        qty=37,
        price=100,
        status=OrderStatus.FILLED,
        time_in_force="GTC",
        deal_type=DealType.algorithmic_close,
    )
    place = Mock(return_value=order)
    order_book = Mock(
        side_effect=AssertionError("Market exit must not use IOC pricing")
    )
    ioc = Mock(side_effect=AssertionError("Market exit must not place an IOC leg"))
    deal.kucoin_futures_api = types.SimpleNamespace(
        get_position=lambda symbol: live_position(
            -37 if short else 37, symbol=deal.kucoin_symbol
        ),
        get_order_book=order_book,
        place_futures_limit_order=ioc,
        place_futures_market_order=place,
    )
    deal.cleanup_native_protection_after_close = Mock()
    deal.controller = types.SimpleNamespace(
        save=lambda bot: bot, update_logs=lambda **kwargs: None
    )
    result = deal.close_all(algorithmic_close=True, market_only=True)
    order_book.assert_not_called()
    ioc.assert_not_called()
    # place_futures_market_order is a reduce-only exit by the FuturesExchange contract.
    place.assert_called_once()
    request = place.call_args.kwargs
    assert request["size"] == 37
    assert request["side"] == side
    assert result.status == Status.completed
    assert result.deal.current_position_qty == 0
    assert result.deal.closing_qty == 37
    assert result.orders[-1].deal_type == DealType.algorithmic_close


def test_planned_entry_price_anchors_the_candle_band(monkeypatch):
    """An explicit entry price replaces the candle anchor; ATR still sizes the band."""
    deal = prepare_recovery_entry_deal(
        monkeypatch,
        position=Position.long,
        previous_close=0.00616,
        current_open=0.00619,
        candle_range=0.000135,
    )
    deal.active_bot.recovery_params = None
    deal.active_bot.entry_price = 0.00610

    limit_price = deal.body_capped_entry_limit_price()

    assert deal._entry_reference_price == 0.00610
    assert limit_price == 0.00616
    assert any("Planned-price entry" in log for log in deal.active_bot.logs)


@pytest.mark.parametrize(
    "position,bids,asks",
    [
        (Position.long, [[97.9, 100]], [[98.1, 100]]),
        (Position.short, [[101.9, 100]], [[102.1, 100]]),
    ],
)
def test_planned_entry_is_rejected_once_the_book_crosses_invalidation(
    position, bids, asks
):
    """A 2% stop from a planned 100 entry invalidates at 98 (long) or 102 (short)."""
    deal = make_sizing_deal(multiplier=1, stop_loss=2)
    deal.active_bot.position = position
    deal.active_bot.entry_price = 100
    attach_order_book(deal, bids=bids, asks=asks)

    with pytest.raises(EntryLiquidityError, match="crossed the planned invalidation"):
        entry_pricing_from(deal).prepare_entry_limit_price(100)
    assert deal.active_bot.status == Status.error


def test_planned_entry_is_submitted_while_the_book_is_above_invalidation():
    deal = make_sizing_deal(multiplier=1, stop_loss=2)
    deal.active_bot.position = Position.long
    deal.active_bot.entry_price = 100
    attach_order_book(deal, bids=[[98.1, 100]], asks=[[98.3, 100]])

    assert entry_pricing_from(deal).prepare_entry_limit_price(100) == 100
    assert deal.active_bot.status != Status.error


def make_planned_entry_position(entry_mode: EntryMode = EntryMode.immediate) -> Any:
    position = cast(Any, FuturesPosition.__new__(FuturesPosition))
    execution = cast(Any, KucoinPositionDeal.__new__(KucoinPositionDeal))
    execution.active_bot = BotModel(
        pair="KATUSDTM",
        name="agent",
        status=Status.pending,
        market_type="FUTURES",
        position=Position.long,
        entry_mode=entry_mode,
        entry_price=100,
        stop_loss=2,
    )
    execution.open_deal = lambda: execution.active_bot
    execution.controller = Mock()
    position.execution = execution
    return position


def filled_entry_order(price: float) -> OrderModel:
    return OrderModel(
        order_id="planned-entry",
        order_type="limit",
        pair="KATUSDTM",
        timestamp=1,
        order_side="buy",
        qty=10,
        price=price,
        status=OrderStatus.FILLED,
        time_in_force="GTC",
        deal_type=DealType.base_order,
    )


@pytest.mark.parametrize("fill_price", [100.5, 99.5, 101])
def test_fill_keeps_the_budgeted_stop_loss_and_the_planned_stop_price(fill_price):
    """Entry 100 with a 2% budgeted stop keeps its stop at 98 whatever the fill."""
    position = make_planned_entry_position()

    position._activate_filled_base_order(filled_entry_order(fill_price))

    bot = position.execution.active_bot
    assert bot.stop_loss == 2
    assert stop_loss_base_price(bot) == 100
    assert protective_stop_price(stop_loss_base_price(bot), 2, 1, 0.01) == 98


def test_fill_beyond_planned_invalidation_measures_the_stop_from_the_fill():
    position = make_planned_entry_position()

    position._activate_filled_base_order(filled_entry_order(97.5))

    bot = position.execution.active_bot
    assert bot.stop_loss == 2
    assert stop_loss_base_price(bot) == 97.5


@pytest.mark.parametrize("unplanned", ["conditional", "no_entry_price"])
def test_conditional_and_unplanned_stops_stay_relative_to_their_fill(unplanned):
    position = make_planned_entry_position(
        EntryMode.conditional_limit
        if unplanned == "conditional"
        else EntryMode.immediate
    )
    if unplanned == "no_entry_price":
        position.execution.active_bot.entry_price = None

    position._activate_filled_base_order(filled_entry_order(99.5))

    bot = position.execution.active_bot
    assert bot.stop_loss == 2
    assert stop_loss_base_price(bot) == 99.5
