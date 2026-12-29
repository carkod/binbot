from collections import deque
from threading import Lock
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest
from pybinbot import (
    BotModel,
    DealModel,
    ExchangeId,
    HyperliquidFutures,
    HyperliquidRateLimiter,
    KucoinKlineIntervals,
    MarketType,
    Status,
)

from streaming import lifecycle as lifecycle_module
from streaming import market_feed as market_feed_module
from streaming.base import BaseStreaming
from streaming.futures_position import FuturesPosition
from streaming.lifecycle import Lifecycle
from streaming.market_feed import HISTORY_CANDLES, MarketFeed, rest_weight_used
from streaming.position_market import PositionMarket

FIFTEEN = KucoinKlineIntervals.FIFTEEN_MINUTES
PERIOD_MS = FIFTEEN.get_ms()
# The open time of the open candle in these tests.
OPEN_MS = 1_790_000_000_000 // PERIOD_MS * PERIOD_MS


def candle(open_ms: int, close: float = 100.0) -> list:
    return [open_ms, 100.0, 102.0, 99.0, close, 10.0, open_ms + PERIOD_MS - 1]


def history(open_ms: int = OPEN_MS, count: int = 200) -> list[list]:
    """Candles up to and including the one open at `open_ms`."""
    return [candle(open_ms - (count - 1 - i) * PERIOD_MS) for i in range(count)]


@pytest.fixture
def clock(monkeypatch):
    """Pin the feed's clock, in milliseconds."""
    now = {"ms": OPEN_MS + 60_000}
    monkeypatch.setattr(market_feed_module, "time", lambda: now["ms"] / 1000)
    return now


def hyperliquid_client(mids: dict[str, dict[str, str]]) -> Any:
    """A Hyperliquid client whose all-mids read answers `mids` per DEX."""
    client = Mock(spec=HyperliquidFutures)
    client.info = Mock()
    client.call.side_effect = lambda _fn, dex, weight: mids[dex]
    return client


def test_history_is_read_once_while_the_candle_period_is_open(clock):
    api = Mock()
    api.get_ui_klines.return_value = history()
    feed = MarketFeed(hyperliquid=None)

    first = feed.klines(api, "SOL", FIFTEEN)
    clock["ms"] += 10 * 60_000
    second = feed.klines(api, "SOL", FIFTEEN)

    api.get_ui_klines.assert_called_once_with(symbol="SOL", interval="15min")
    assert second is first


def test_a_closed_candle_period_reads_only_the_recent_candles(clock):
    api = Mock()
    api.get_ui_klines.return_value = history()
    feed = MarketFeed(hyperliquid=None)
    feed.klines(api, "SOL", FIFTEEN)

    clock["ms"] = OPEN_MS + PERIOD_MS + 30_000
    # The exchange's final values for the candle that just closed, and the
    # new open candle.
    api.get_ui_klines.return_value = [
        candle(OPEN_MS, close=105),
        candle(OPEN_MS + PERIOD_MS, close=106),
    ]
    candles = feed.klines(api, "SOL", FIFTEEN)

    api.get_ui_klines.assert_called_with(symbol="SOL", interval="15min", limit=2)
    assert [row[4] for row in candles[-2:]] == [105, 106]
    assert candles[-1][0] == OPEN_MS + PERIOD_MS
    assert len(candles) == 201

    # The rest of that period reads nothing more.
    clock["ms"] += 5 * 60_000
    feed.klines(api, "SOL", FIFTEEN)
    assert api.get_ui_klines.call_count == 2


def test_merged_history_keeps_a_bounded_number_of_candles(clock):
    api = Mock()
    api.get_ui_klines.return_value = history(count=HISTORY_CANDLES)
    feed = MarketFeed(hyperliquid=None)
    feed.klines(api, "SOL", FIFTEEN)

    clock["ms"] = OPEN_MS + PERIOD_MS + 30_000
    api.get_ui_klines.return_value = [candle(OPEN_MS), candle(OPEN_MS + PERIOD_MS)]
    candles = feed.klines(api, "SOL", FIFTEEN)

    assert len(candles) == HISTORY_CANDLES
    assert candles[-1][0] == OPEN_MS + PERIOD_MS


def test_btc_benchmark_is_read_once_for_every_bot_of_a_sweep(clock):
    futures_api = Mock()
    futures_api.get_ui_klines.return_value = history()
    benchmark_api = Mock()
    benchmark_api.get_ui_klines.return_value = history()
    base = cast(Any, BaseStreaming.__new__(BaseStreaming))
    base.exchange = ExchangeId.HYPERLIQUID
    base.interval = FIFTEEN
    base.benchmark_api = benchmark_api
    base.benchmark_symbol = "BTC"
    base.market_feed = MarketFeed(hyperliquid=None)

    for symbol in ("SOL", "ETH", "xyz:TSLA", "kPEPE"):
        market = cast(Any, PositionMarket.__new__(PositionMarket))
        market.api = futures_api
        market.market_symbol = symbol
        market.base_streaming = base
        market.dataframe_ops()

    benchmark_api.get_ui_klines.assert_called_once_with(symbol="BTC", interval="15min")
    assert futures_api.get_ui_klines.call_count == 4


def test_sweep_mids_move_the_open_candle(clock):
    client = hyperliquid_client({"": {"SOL": "103.5", "BTC": "98.0"}})
    api = Mock()
    api.get_ui_klines.side_effect = lambda **_: history()
    feed = MarketFeed(hyperliquid=client)
    feed.klines(api, "SOL", FIFTEEN)
    feed.klines(api, "BTC", FIFTEEN)

    feed.start_sweep()

    sol = feed.klines(api, "SOL", FIFTEEN)
    btc = feed.klines(api, "BTC", FIFTEEN)
    assert sol[-1] == [OPEN_MS, 100.0, 103.5, 99.0, 103.5, 10.0, OPEN_MS + 899_999]
    assert btc[-1] == [OPEN_MS, 100.0, 102.0, 98.0, 98.0, 10.0, OPEN_MS + 899_999]
    # The closed candles keep the exchange's values.
    assert sol[-2] == candle(OPEN_MS - PERIOD_MS)
    assert api.get_ui_klines.call_count == 2
    # One all-mids read for the main DEX.
    client.call.assert_called_once_with(client.info.all_mids, "", weight=2)


def test_mids_open_the_new_candle_until_the_exchange_candle_is_read(clock):
    client = hyperliquid_client({"": {"SOL": "103.5"}})
    api = Mock()
    api.get_ui_klines.return_value = history()
    feed = MarketFeed(hyperliquid=client)
    feed.klines(api, "SOL", FIFTEEN)

    clock["ms"] = OPEN_MS + PERIOD_MS + 10_000
    feed.start_sweep()

    new_open = OPEN_MS + PERIOD_MS
    assert feed.series[("SOL", FIFTEEN)].live == [
        new_open,
        103.5,
        103.5,
        103.5,
        103.5,
        0.0,
        new_open + 899_999,
    ]

    api.get_ui_klines.return_value = [candle(OPEN_MS), candle(new_open, close=104)]
    candles = feed.klines(api, "SOL", FIFTEEN)
    assert candles[-1] == candle(new_open, close=104)
    assert [row[0] for row in candles[-3:]] == [
        OPEN_MS - PERIOD_MS,
        OPEN_MS,
        new_open,
    ]


def test_symbols_of_closed_bots_leave_the_store(clock):
    client = hyperliquid_client(
        {"": {"SOL": "100", "BTC": "100"}, "xyz": {"xyz:TSLA": "200"}}
    )
    api = Mock()
    api.get_ui_klines.side_effect = lambda **_: history()
    feed = MarketFeed(hyperliquid=client)
    for symbol in ("SOL", "xyz:TSLA", "BTC"):
        feed.klines(api, symbol, FIFTEEN)

    feed.start_sweep()
    assert {symbol for symbol, _ in feed.series} == {"SOL", "xyz:TSLA", "BTC"}
    # The TSLA bot closed: only SOL and the benchmark are read in this sweep.
    feed.klines(api, "SOL", FIFTEEN)
    feed.klines(api, "BTC", FIFTEEN)
    client.call.reset_mock()

    feed.start_sweep()

    assert {symbol for symbol, _ in feed.series} == {"SOL", "BTC"}
    # No bot trades on the xyz DEX any more, so its mids are not read.
    client.call.assert_called_once_with(client.info.all_mids, "", weight=2)


def test_a_symbol_without_a_mid_is_read_again_in_full(clock):
    client = hyperliquid_client({"": {"BTC": "100"}})
    api = Mock()
    api.get_ui_klines.side_effect = lambda **_: history()
    feed = MarketFeed(hyperliquid=client)
    feed.klines(api, "SOL", FIFTEEN)

    feed.start_sweep()
    feed.klines(api, "SOL", FIFTEEN)

    assert api.get_ui_klines.call_args_list[-1].kwargs == {
        "symbol": "SOL",
        "interval": "15min",
    }
    assert api.get_ui_klines.call_count == 2


def test_failed_mids_read_does_not_stop_the_sweep(clock):
    client = Mock(spec=HyperliquidFutures)
    client.info = Mock()
    client.call.side_effect = OSError("network down")
    api = Mock()
    api.get_ui_klines.return_value = history()
    feed = MarketFeed(hyperliquid=client)
    feed.klines(api, "SOL", FIFTEEN)

    feed.start_sweep()

    # The open candle is unknown, so the next read loads the history again.
    assert feed.series == {}
    assert feed.price(api, "SOL") == api.get_ticker_price.return_value


def test_kucoin_candles_are_read_again_every_sweep(clock):
    api = Mock()
    api.get_ui_klines.return_value = history()
    feed = MarketFeed(hyperliquid=None)
    feed.klines(api, "SOLUSDTM", FIFTEEN)

    feed.start_sweep()
    feed.klines(api, "SOLUSDTM", FIFTEEN)

    assert api.get_ui_klines.call_count == 2
    assert api.get_ui_klines.call_args.kwargs == {
        "symbol": "SOLUSDTM",
        "interval": "15min",
    }


def test_price_reads_the_sweep_mid_and_falls_back_to_the_ticker(clock):
    client = hyperliquid_client({"": {"SOL": "101.25", "BTC": "100"}})
    api = Mock()
    api.get_ui_klines.return_value = history()
    api.get_ticker_price.return_value = 55.0
    feed = MarketFeed(hyperliquid=client)
    feed.klines(api, "SOL", FIFTEEN)
    feed.start_sweep()

    assert feed.price(api, "SOL") == 101.25
    api.get_ticker_price.assert_not_called()
    assert feed.price(api, "xyz:TSLA") == 55.0
    api.get_ticker_price.assert_called_once_with("xyz:TSLA")


def test_a_streamed_candle_of_the_open_period_replaces_the_rest_refresh(clock):
    api = Mock()
    api.get_ui_klines.return_value = history()
    feed = MarketFeed(hyperliquid=None)
    feed.klines(api, "SOL", FIFTEEN)

    clock["ms"] = OPEN_MS + PERIOD_MS + 10_000
    feed.apply_candle("SOL", FIFTEEN, candle(OPEN_MS, close=105))
    feed.apply_candle("SOL", FIFTEEN, candle(OPEN_MS + PERIOD_MS, close=107))
    candles = feed.klines(api, "SOL", FIFTEEN)

    api.get_ui_klines.assert_called_once()
    assert [row[4] for row in candles[-2:]] == [105, 107]


def test_rest_weight_counts_only_the_last_minute(monkeypatch):
    limiter = cast(Any, HyperliquidRateLimiter.__new__(HyperliquidRateLimiter))
    limiter.window_seconds = 60.0
    limiter._lock = Lock()
    limiter._calls = deque([(100.0, 28), (130.0, 20), (150.0, 2)])
    monkeypatch.setattr(market_feed_module, "monotonic", lambda: 165.0)

    assert rest_weight_used(limiter) == 22


def test_lifecycle_reads_the_current_price_from_the_sweep_mids(monkeypatch, clock):
    bot = BotModel(
        pair="SOLUSDC",
        name="agent",
        market_type=MarketType.FUTURES,
        status=Status.active,
        deal=DealModel(opening_price=100, opening_qty=1, base_order_size=1),
    )
    futures_api = Mock()
    futures_api.get_ui_klines.return_value = history()
    feed = MarketFeed(hyperliquid=hyperliquid_client({"": {"SOL": "101.25"}}))
    feed.klines(futures_api, "SOL", FIFTEEN)
    feed.start_sweep()
    execution = Mock(active_bot=bot, exchange_symbol="SOL", price_precision=2)
    execution.awaiting_close_confirmation.return_value = False
    execution.close_fill_missing.return_value = False
    base = SimpleNamespace(
        interval=FIFTEEN,
        exchange=ExchangeId.HYPERLIQUID,
        futures_api=futures_api,
        market_feed=feed,
        symbols_crud=Mock(),
    )
    monkeypatch.setattr(FuturesPosition, "dataframe_ops", lambda *_, **__: ([], []))
    monkeypatch.setattr(FuturesPosition, "df", None, raising=False)
    monkeypatch.setattr(FuturesPosition, "btc_df", None, raising=False)
    monkeypatch.setattr(FuturesPosition, "build_bb_metrics", lambda _: None)
    monkeypatch.setattr(FuturesPosition, "order_updates", lambda _: bot)
    monkeypatch.setattr(
        FuturesPosition, "position_updates", lambda _, position=None: bot
    )
    lifecycle = Lifecycle(execution, cast(BaseStreaming, base))
    exit_ = Mock(return_value=bot)
    monkeypatch.setattr(lifecycle, "exit", exit_)

    lifecycle.process_tick()

    exit_.assert_called_once_with(101.25)
    assert bot.deal.current_price == 101.25
    futures_api.get_ticker_price.assert_not_called()


def test_a_period_the_exchange_omits_is_never_a_settled_close(clock):
    client = hyperliquid_client({"": {"SOL": "90"}})
    api = Mock()
    api.get_ui_klines.return_value = history()
    feed = MarketFeed(hyperliquid=client)
    feed.klines(api, "SOL", FIFTEEN)

    # A period without an exchange candle: only the mid is known.
    clock["ms"] = OPEN_MS + PERIOD_MS + 10_000
    feed.start_sweep()
    api.get_ui_klines.return_value = [candle(OPEN_MS)]
    candles = feed.klines(api, "SOL", FIFTEEN)
    # It still shows as the open candle while its period runs.
    assert candles[-1][0] == OPEN_MS + PERIOD_MS
    assert candles[-1][4] == 90

    # The next period: the exchange returns no row for the omitted one.
    clock["ms"] = OPEN_MS + 2 * PERIOD_MS + 10_000
    feed.start_sweep()
    api.get_ui_klines.return_value = [candle(OPEN_MS + 2 * PERIOD_MS)]
    candles = feed.klines(api, "SOL", FIFTEEN)

    assert [row[0] for row in candles[-2:]] == [OPEN_MS, OPEN_MS + 2 * PERIOD_MS]


def test_an_expired_mid_only_candle_is_not_returned_before_it_is_replaced(clock):
    client = hyperliquid_client({"": {"SOL": "90"}})
    api = Mock()
    api.get_ui_klines.return_value = history()
    feed = MarketFeed(hyperliquid=client)
    feed.klines(api, "SOL", FIFTEEN)

    clock["ms"] = OPEN_MS + PERIOD_MS + 10_000
    feed.start_sweep()
    # The closed period gets its final values; the new one has no candle yet.
    api.get_ui_klines.return_value = [candle(OPEN_MS)]
    feed.klines(api, "SOL", FIFTEEN)

    clock["ms"] = OPEN_MS + 2 * PERIOD_MS + 10_000
    candles = feed.klines(api, "SOL", FIFTEEN)

    assert candles[-1][0] == OPEN_MS


def test_a_mid_only_candle_that_expires_during_a_tick_does_not_close_the_bot(
    monkeypatch, clock
):
    """The period can end between the candle read and the exit decision."""
    client = hyperliquid_client({"": {"SOL": "90"}})
    api = Mock()
    api.get_ui_klines.return_value = history()
    feed = MarketFeed(hyperliquid=client)
    feed.klines(api, "SOL", FIFTEEN)
    clock["ms"] = OPEN_MS + 2 * PERIOD_MS - 1_000
    feed.start_sweep()

    bot = BotModel(
        pair="SOLUSDC",
        market_type=MarketType.FUTURES,
        status=Status.active,
        deal=DealModel(opening_price=100, opening_qty=1),
    )
    execution = Mock(active_bot=bot, price_precision=2)
    lifecycle = Lifecycle(
        execution, cast(BaseStreaming, SimpleNamespace(interval=FIFTEEN))
    )
    lifecycle.klines = feed.klines(api, "SOL", FIFTEEN)
    lifecycle.klines_read_ms = clock["ms"]
    # The exchange calls of the tick run past the period boundary.
    clock["ms"] += 5_000
    monkeypatch.setattr(lifecycle_module, "time", lambda: clock["ms"] / 1000)
    stop_loss = Mock(return_value=bot)
    monkeypatch.setattr(lifecycle, "execute_stop_loss", stop_loss)
    execution.awaiting_close_confirmation.return_value = False

    lifecycle.exit(90)

    assert stop_loss.call_args.args[0][-1][0] == OPEN_MS


@pytest.mark.parametrize("swept", [False, True])
def test_an_omitted_period_never_closes_on_its_open_snapshot(clock, swept):
    client = hyperliquid_client({"": {"SOL": "96"}})
    api = Mock()
    # The candle of the open period was read while it traded at 94.
    api.get_ui_klines.return_value = [*history()[:-1], candle(OPEN_MS, close=94)]
    feed = MarketFeed(hyperliquid=client)
    feed.klines(api, "SOL", FIFTEEN)

    clock["ms"] = OPEN_MS + PERIOD_MS + 10_000
    if swept:
        feed.start_sweep()
    api.get_ui_klines.return_value = [candle(OPEN_MS + PERIOD_MS)]
    candles = feed.klines(api, "SOL", FIFTEEN)

    assert [row[0] for row in candles[-2:]] == [
        OPEN_MS - PERIOD_MS,
        OPEN_MS + PERIOD_MS,
    ]


def test_a_later_read_confirms_a_period_that_was_omitted(clock):
    api = Mock()
    api.get_ui_klines.return_value = history()
    feed = MarketFeed(hyperliquid=None)
    feed.klines(api, "SOL", FIFTEEN)
    clock["ms"] = OPEN_MS + PERIOD_MS + 10_000
    api.get_ui_klines.return_value = [candle(OPEN_MS + PERIOD_MS)]
    feed.klines(api, "SOL", FIFTEEN)

    clock["ms"] = OPEN_MS + 2 * PERIOD_MS + 10_000
    api.get_ui_klines.return_value = [
        candle(OPEN_MS, close=105),
        candle(OPEN_MS + PERIOD_MS, close=106),
        candle(OPEN_MS + 2 * PERIOD_MS),
    ]
    candles = feed.klines(api, "SOL", FIFTEEN)

    # The read reaches back to the oldest unconfirmed candle.
    api.get_ui_klines.assert_called_with(symbol="SOL", interval="15min", limit=3)
    assert [row[4] for row in candles[-3:-1]] == [105, 106]
