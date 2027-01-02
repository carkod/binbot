"""The simulated Hyperliquid and a paper trade through streaming.

Only Hyperliquid's market data is faked; orders, fills, the deal code and the
paper tables are the real ones.
"""

from time import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pybinbot import (
    BotBase,
    BotModel,
    ContractSpec,
    DealType,
    ExchangeId,
    ExchangeOrder,
    FundingRateHistoryPoint,
    HyperliquidFutures,
    HyperliquidOrderRejected,
    KucoinKlineIntervals,
    MarketType,
    OrderBookSnapshot,
    OrderSide,
    OrderStatus,
    Position,
    Status,
    StopDirection,
    TimeInForce,
)
from sqlmodel import Session, func, select

from api.databases.crud.paper_bot_crud import PaperBotCrud
from api.databases.tables.bot_table import BotTable, PaperBotTable
from api.databases.tables.deal_table import DealTable
from api.databases.tables.order_table import ExchangeOrderTable
from api.deals.futures.futures_deal import FuturesPositionDeal
from api.deals.futures.simulated_deal import SimulatedPositionDeal
from api.exchange_apis.simulated.hyperliquid import SimulatedHyperliquidFutures
from streaming.base import BaseStreaming
from streaming.main import report_position_failure
from streaming.market_feed import MarketFeed
from streaming.paper import PaperStreaming
from streaming.position_manager import PositionManager

MINUTE_MS = 60_000
CLOCK = "api.exchange_apis.simulated.hyperliquid.time"


class Market:
    """The public Hyperliquid data the simulator reads."""

    def __init__(self) -> None:
        self.price = 100.0
        self.depth = 1000.0
        self.minutes: list[list] = []
        self.minute_reads = 0
        self.funding_rate = 0.0
        self.funding_starts: list[int] = []
        self.now_ms = int(time() * 1000)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        market = self

        def contract_spec(api, symbol):
            return ContractSpec(
                symbol=symbol,
                settle_currency="USDC",
                multiplier=1,
                lot_size=0.01,
                min_size=0.01,
                tick_size=0.01,
                price_significant_figures=5,
                min_notional=10,
                max_leverage=20,
            )

        def order_book(api, symbol, depth=20):
            return OrderBookSnapshot(
                symbol=symbol,
                bids=[(market.price - 0.1, market.depth), (market.price - 1, 1000.0)],
                asks=[(market.price + 0.1, market.depth), (market.price + 1, 1000.0)],
                timestamp=market.now_ms,
            )

        def klines(api, symbol, interval, limit=None, start_time=None, end_time=None):
            if interval == "1min":
                market.minute_reads += 1
                return market.minutes
            step = 15 * MINUTE_MS
            first = (market.now_ms // step - 499) * step
            return [
                [
                    first + i * step,
                    market.price,
                    market.price + 0.2,
                    market.price - 0.2,
                    market.price,
                    1000.0,
                    first + (i + 1) * step - 1,
                ]
                for i in range(500)
            ]

        def funding(api, symbol, start_at, end_at):
            market.funding_starts.append(start_at)
            return [
                FundingRateHistoryPoint(
                    symbol=symbol, funding_rate=market.funding_rate, timepoint=end_at
                )
            ]

        for name, fake in (
            # The client formats orders from these rules too.
            ("_contract_rules", contract_spec),
            ("get_order_book", order_book),
            ("get_ui_klines", klines),
            ("get_public_funding_history", funding),
            ("get_ticker_price", lambda api, symbol: market.price),
        ):
            monkeypatch.setattr(SimulatedHyperliquidFutures, name, fake)
        monkeypatch.setattr(CLOCK, lambda: market.now_ms / 1000)

    def pass_minutes(self, minutes: int) -> None:
        self.now_ms += minutes * MINUTE_MS

    def candle(self, *, open: float, high: float, low: float) -> list:
        """A closed minute that started after the current time."""
        start = (self.now_ms // MINUTE_MS + 1) * MINUTE_MS
        self.now_ms = start + 2 * MINUTE_MS
        return [start, open, high, low, open, 1.0, start + MINUTE_MS - 1]


@pytest.fixture
def market(monkeypatch: pytest.MonkeyPatch) -> Market:
    market = Market()
    market.install(monkeypatch)
    return market


@pytest.fixture
def symbol() -> str:
    """A market of its own: the in-memory database is shared by all tests."""
    return f"SIM{uuid4().hex[:8]}"


def buy(api, symbol, price, **kwargs):
    return api.place_futures_limit_order(
        symbol=symbol,
        side=OrderSide.buy,
        size=1,
        leverage=1,
        price=price,
        **kwargs,
    )


def read(api, symbol, order_id) -> ExchangeOrder:
    order = api.get_order(symbol, order_id)
    assert order is not None
    return order


def stop_sell(api, symbol, trigger, limit, direction=StopDirection.down):
    return api.place_futures_stop_limit_order(
        symbol=symbol,
        side=OrderSide.sell,
        size=1,
        leverage=1,
        price=limit,
        stop=direction,
        stop_price=trigger,
    )


def test_a_marketable_order_pays_the_book_and_the_taker_fee(market, symbol):
    market.depth = 0.25
    api = SimulatedHyperliquidFutures()

    order = buy(api, symbol, 105)

    # 0.25 at 100.1 and the other 0.75 at 101.
    assert order.status == OrderStatus.FILLED
    assert order.price == pytest.approx(0.25 * 100.1 + 0.75 * 101)
    fill = api.list_fills(symbol, order.order_id)[0]
    assert fill.fee == pytest.approx(order.price * 0.00045)
    position = api.get_position(symbol)
    assert position is not None
    assert (position.side, position.quantity) == (Position.long, 1)


def test_a_resting_limit_needs_the_price_to_trade_through_it(market, symbol):
    api = SimulatedHyperliquidFutures()
    order = buy(api, symbol, 99)
    assert order.status == OrderStatus.NEW

    market.minutes = [market.candle(open=100, high=100, low=99)]
    market.price = 99
    touched = read(api, symbol, order.order_id)
    assert touched.status == OrderStatus.NEW

    market.price = 98.9
    through = read(api, symbol, order.order_id)
    assert through.status == OrderStatus.FILLED
    assert through.avg_price == 99


def test_a_post_only_order_that_would_cross_is_rejected(market, symbol):
    api = SimulatedHyperliquidFutures()

    with pytest.raises(HyperliquidOrderRejected):
        buy(api, symbol, 105, post_only=True)

    assert api.get_position(symbol) is None


def test_the_unfilled_part_of_an_ioc_order_is_cancelled(market, symbol):
    market.depth = 0.4
    api = SimulatedHyperliquidFutures()

    order = buy(api, symbol, 100.1, time_in_force=TimeInForce.ioc)

    assert order.status == OrderStatus.CANCELED
    assert order.qty == pytest.approx(0.4)


def test_a_wick_between_two_checks_fills_the_stop(market, symbol):
    api = SimulatedHyperliquidFutures()
    buy(api, symbol, 105)
    stop = stop_sell(api, symbol, trigger=97, limit=96)

    market.minutes = [market.candle(open=99, high=99.5, low=96.5)]
    market.pass_minutes(15)

    filled = read(api, symbol, stop.order_id)
    assert filled.status == OrderStatus.FILLED
    assert filled.avg_price == 97
    assert api.get_position(symbol) is None


@pytest.mark.parametrize("position", [Position.long, Position.short])
@pytest.mark.parametrize(
    "first_observation", ["crossing", "candle_touch", "live_touch"]
)
def test_a_take_profit_fills_only_after_price_trades_through(
    market, symbol, position, first_observation
):
    api = SimulatedHyperliquidFutures()
    long = position == Position.long
    api.place_futures_limit_order(
        symbol=symbol,
        side=OrderSide.buy if long else OrderSide.sell,
        size=1,
        leverage=1,
        price=105 if long else 95,
    )
    target_price = 103 if long else 97
    target = api.place_futures_stop_limit_order(
        symbol=symbol,
        side=OrderSide.sell if long else OrderSide.buy,
        size=1,
        leverage=1,
        price=target_price,
        stop=StopDirection.up if long else StopDirection.down,
        stop_price=target_price,
    )

    if first_observation == "candle_touch":
        market.minutes = [
            market.candle(
                open=100, high=max(100, target_price), low=min(100, target_price)
            )
        ]
        market.pass_minutes(15)
        touched = read(api, symbol, target.order_id)
        assert touched.status == OrderStatus.NEW
        assert touched.triggered is True
        market.price = target_price
        assert read(api, symbol, target.order_id).status == OrderStatus.NEW

    through = target_price + (1 if long else -1)
    crossing = market.candle(open=100, high=max(100, through), low=min(100, through))
    if first_observation == "live_touch":
        market.now_ms = crossing[0] + 15_000
        market.price = target_price
        touched = read(api, symbol, target.order_id)
        assert touched.status == OrderStatus.NEW
        assert touched.triggered is True

        # The next quote misses the later crossing in the same minute.
        market.now_ms = crossing[-1] + 1
        market.price = 100

    market.minutes.append(crossing)
    market.pass_minutes(15)
    filled = read(api, symbol, target.order_id)
    assert filled.status == OrderStatus.FILLED
    assert filled.avg_price == target_price
    assert api.get_position(symbol) is None


def test_the_stop_loss_fills_first_when_one_candle_reaches_both(market, symbol):
    api = SimulatedHyperliquidFutures()
    buy(api, symbol, 105)
    target = stop_sell(api, symbol, 103, 103, direction=StopDirection.up)
    stop = stop_sell(api, symbol, trigger=97, limit=96)

    market.minutes = [market.candle(open=100, high=104, low=96.5)]
    market.pass_minutes(15)

    assert read(api, symbol, stop.order_id).status == OrderStatus.FILLED
    assert read(api, symbol, target.order_id).status == OrderStatus.CANCELED
    assert api.get_position(symbol) is None


def test_a_stop_limit_the_price_gapped_past_keeps_resting(market, symbol):
    api = SimulatedHyperliquidFutures()
    buy(api, symbol, 105)
    stop = stop_sell(api, symbol, trigger=97, limit=96)

    market.price = 94
    order = read(api, symbol, stop.order_id)

    assert order.status == OrderStatus.NEW
    assert order.triggered is True
    assert api.list_protective_orders(symbol) == []


def test_candles_before_an_order_existed_do_not_fill_it(market, symbol):
    api = SimulatedHyperliquidFutures()
    earlier = market.candle(open=100, high=100, low=90)
    order = buy(api, symbol, 99)

    market.minutes = [earlier]
    market.pass_minutes(15)

    assert read(api, symbol, order.order_id).status == OrderStatus.NEW


def test_one_minute_candles_are_not_read_on_every_check(market, symbol):
    api = SimulatedHyperliquidFutures()
    market.now_ms = (market.now_ms // (15 * MINUTE_MS)) * 15 * MINUTE_MS
    order = buy(api, symbol, 99)
    market.minute_reads = 0

    market.pass_minutes(2)
    read(api, symbol, order.order_id)
    assert market.minute_reads == 0

    market.pass_minutes(15)
    read(api, symbol, order.order_id)
    assert market.minute_reads == 1


def test_orders_survive_a_restart(market, symbol):
    order = buy(SimulatedHyperliquidFutures(), symbol, 99)

    market.price = 98
    restarted = SimulatedHyperliquidFutures()

    assert read(restarted, symbol, order.order_id).status == OrderStatus.FILLED


def test_a_long_pays_a_positive_funding_rate_and_a_short_receives_it(market, symbol):
    market.funding_rate = 0.001
    api = SimulatedHyperliquidFutures()

    long = api.position_funding(symbol, Position.long, 2, 100, 1, 2)
    short = api.position_funding(symbol, Position.short, 2, 100, 1, 2)

    assert (long, short) == (pytest.approx(-0.2), pytest.approx(0.2))


def test_a_failed_book_read_rejects_the_order_so_it_can_be_sent_again(
    market, symbol, monkeypatch
):
    api = SimulatedHyperliquidFutures()
    monkeypatch.setattr(
        SimulatedHyperliquidFutures,
        "get_order_book",
        Mock(side_effect=TimeoutError("book unavailable")),
    )

    with pytest.raises(HyperliquidOrderRejected):
        buy(api, symbol, 105)

    assert api.get_position(symbol) is None


def test_prices_from_before_a_stop_triggered_do_not_fill_it(market, symbol):
    market.now_ms = (market.now_ms // MINUTE_MS) * MINUTE_MS
    api = SimulatedHyperliquidFutures()
    buy(api, symbol, 105)
    stop = stop_sell(api, symbol, trigger=97, limit=96)
    start = market.now_ms + MINUTE_MS
    market.now_ms = start + 30_000
    market.price = 94
    assert read(api, symbol, stop.order_id).triggered is True

    # The minute opened at 100 before the price fell through the stop.
    market.minutes = [[start, 100, 100, 94, 94, 1.0, start + MINUTE_MS - 1]]
    market.pass_minutes(15)

    assert read(api, symbol, stop.order_id).status == OrderStatus.NEW


def test_a_stop_that_opens_past_its_limit_fills_on_the_rebound(market, symbol):
    api = SimulatedHyperliquidFutures()
    buy(api, symbol, 105)
    stop = stop_sell(api, symbol, trigger=97, limit=96)

    market.minutes = [market.candle(open=94, high=96.5, low=93)]
    market.pass_minutes(15)
    # The price is below the limit again, so only the candle shows the rebound.
    market.price = 95

    filled = read(api, symbol, stop.order_id)
    assert filled.status == OrderStatus.FILLED
    assert filled.avg_price == 96


def test_a_quote_read_before_an_order_existed_does_not_fill_it(market, symbol):
    read_before = market.now_ms - 5_000
    api = SimulatedHyperliquidFutures(live_quote=lambda _: (96.9, read_before))
    stop = stop_sell(api, symbol, trigger=97, limit=96)

    assert read(api, symbol, stop.order_id).status == OrderStatus.NEW


def test_funding_starts_when_the_entry_filled_not_when_it_was_sent(monkeypatch):
    monkeypatch.setattr(FuturesPositionDeal, "record_exchange_fees", lambda _: True)
    deal: Any = object.__new__(SimulatedPositionDeal)
    entry = SimpleNamespace(deal_type=DealType.base_order, order_id="paper-entry")
    deal.active_bot = SimpleNamespace(
        id=uuid4(),
        position=Position.long,
        orders=[entry],
        deal=SimpleNamespace(
            opening_price=100,
            opening_timestamp=1_000,
            closing_qty=1,
            closing_timestamp=9_000,
        ),
    )
    deal.exchange_symbol = "SOL"
    deal.controller = Mock()
    deal.futures_api = Mock()
    deal.futures_api.get_order_execution.return_value = (1, 100, 5_000)
    deal.futures_api.position_funding.return_value = -0.1

    assert deal.record_exchange_fees() is True

    deal.futures_api.position_funding.assert_called_once_with(
        "SOL", Position.long, 1, 100, 5_000, 9_000
    )


def live_streaming(symbols: Any) -> BaseStreaming:
    live: Any = object.__new__(BaseStreaming)
    live.exchange = ExchangeId.HYPERLIQUID
    # Creating a client sends no request; PaperStreaming only borrows its
    # rate limiter.
    live.futures_api = HyperliquidFutures()
    live.market_feed = MarketFeed(hyperliquid=None)
    live.benchmark_api = SimulatedHyperliquidFutures()
    live.benchmark_symbol = "BTC"
    live.interval = KucoinKlineIntervals.FIFTEEN_MINUTES
    live.symbols_crud = symbols
    live.swing_protection_feed = None
    live.config = Mock()
    live.telegram_delivery = Mock()
    return live


def row_counts(session: Session) -> list[int]:
    return [
        session.exec(select(func.count()).select_from(table)).one()
        for table in (BotTable, DealTable, ExchangeOrderTable)
    ]


def test_a_paper_trade_runs_from_entry_to_stop_without_live_rows(
    market, symbol, create_test_tables
):
    market.funding_rate = 0.001
    pair = f"{symbol}USDCM"
    symbols = SimpleNamespace(
        get_symbol=lambda _: SimpleNamespace(
            symbol=symbol,
            price_precision=2,
            qty_precision=2,
            futures_leverage=1,
            cooldown=0,
        )
    )
    with Session(create_test_tables) as session:
        live_before = row_counts(session)
    bot = PaperBotCrud().create(
        BotBase(
            pair=pair,
            fiat="USDC",
            market_type=MarketType.FUTURES,
            position=Position.long,
            fiat_order_size=100,
            futures_leverage=1,
            stop_loss=3,
        )
    )

    SimulatedPositionDeal(
        BotModel.dump_from_table(bot),
        futures_api=SimulatedHyperliquidFutures(),
        symbols_crud=symbols,  # type: ignore[arg-type]
        interval_ms=900_000,
    ).open_deal()
    paper = PaperStreaming(live_streaming(symbols))
    assert pair in paper.active_bot_pairs

    PositionManager(paper, pair).process_deal()
    active = paper.get_current_bot(pair)
    assert active is not None
    assert active.status == Status.active
    stop_price = active.deal.stop_loss_price
    assert stop_price == pytest.approx(active.deal.opening_price * 0.97, abs=0.02)

    market.pass_minutes(1)
    market.price = stop_price - 0.05
    PositionManager(paper, pair).process_deal()

    with Session(create_test_tables) as session:
        assert row_counts(session) == live_before
        closed = session.get(PaperBotTable, bot.id)
        assert closed is not None
        deal = closed.deal
        assert closed.status == Status.completed
        assert deal.closing_price == pytest.approx(market.price)
        assert deal.total_commissions == pytest.approx(
            (deal.opening_price + deal.closing_price) * deal.closing_qty * 0.00045
        )
        assert deal.total_funding == pytest.approx(
            -deal.closing_qty * deal.opening_price * 0.001
        )
        entry_fill = SimulatedHyperliquidFutures().get_order_execution(
            str(closed.orders[0].order_id), symbol
        )
        assert market.funding_starts == [entry_fill[2]]
        assert [order.deal_type for order in closed.orders] == [
            DealType.base_order,
            DealType.stop_loss,
        ]


def test_paper_trading_needs_hyperliquid_as_the_live_exchange():
    live: Any = object.__new__(BaseStreaming)
    live.futures_api = Mock()
    live.exchange = ExchangeId.KUCOIN

    with pytest.raises(NotImplementedError, match="Hyperliquid"):
        PaperStreaming(live)


@pytest.mark.parametrize("enabled", [True, False])
def test_paper_failure_alerts_follow_the_saved_paper_switch(enabled):
    paper: Any = object.__new__(PaperStreaming)
    paper.autotrade_crud = Mock()
    paper.autotrade_crud.get_settings.return_value = SimpleNamespace(
        telegram_signals=enabled
    )
    paper.bot_controller = Mock()
    paper.telegram_delivery = Mock()
    paper.get_current_bot = Mock(return_value=None)

    report_position_failure(paper, "SOLUSDCM", "boom")

    assert paper.telegram_delivery.send_once.called is enabled
