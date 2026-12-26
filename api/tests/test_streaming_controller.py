import time
import types
from typing import Any, cast

import pytest
from pybinbot import (
    KucoinKlineIntervals,
    DealType,
    DealModel,
    ExchangeId,
    EntryMode,
    MarketType,
    OrderModel,
    OrderSide,
    OrderStatus,
    Position,
    Status,
)

from api.databases.tables.bot_table import BotTable
from api.databases.tables.deal_table import DealTable
from api.deals.futures.futures_deal import FuturesPositionDeal
from streaming.base import BaseStreaming
from streaming.futures_position import FuturesPosition
from streaming.position_manager import PositionManager
from tests.test_kucoin_futures_stop_loss import _exchange_order, _position


def contract_symbol(bot: Any) -> str:
    """The KuCoin futures contract a test bot trades (XBTUSDT -> XBTUSDTM)."""
    return bot.pair if bot.pair.endswith("M") else f"{bot.pair}M"


def record(log: list[Any], entries: list[Any], result: Any) -> Any:
    """Record calls made through a faked exchange method, then answer."""
    log.extend(entries)
    return result


class TestPositionManager:
    def _make_base_streaming(self, monkeypatch, active_pairs=None, fiat="USDT"):
        monkeypatch.setattr(
            "streaming.base.AutotradeCrud.get_settings",
            lambda self: types.SimpleNamespace(
                exchange_id=ExchangeId.KUCOIN, fiat=fiat
            ),
        )

        # Import inside to ensure workspace imports resolve during tests
        # Monkeypatch internal controller classes BEFORE instantiating BaseStreaming
        # to prevent real DB queries during __init__
        class DummyBotCrud:
            def __init__(self, *args, **kwargs):
                self.saved = []
                # sessions may be passed by BaseStreaming but unused here
                self.session = kwargs.get("session") if kwargs else None

            def get_active_pairs(self):
                return []

            def get_one(self, symbol, status):
                raise Exception("No real DB access in tests")

            def save(self, bot):
                self.saved.append(bot)

        class DummySymbolsCrud:
            def __init__(self):
                self.saved = []

            # Minimal symbol resolver used by PositionManager.__init__
            def get_symbol(self, symbol: str):
                # Assume 4-letter quote (USDT/USDC). Good enough for tests.
                base, quote = symbol[:-4], symbol[-4:]
                return types.SimpleNamespace(
                    base_asset=base,
                    quote_asset=quote,
                    price_precision=4,
                    qty_precision=4,
                )

        class DummyKucoinApi:
            def __init__(self, *args, **kwargs):
                pass

            def get_ui_klines(self, symbol, interval, limit=200):
                # Return list of lists (raw klines format)
                current_time = int(time.time() * 1000)
                klines = []
                for i in range(200):
                    timestamp = current_time - (200 - i) * 60000
                    base_price = 100
                    variation = (i % 10) - 5
                    open_price = base_price + variation
                    high_price = base_price + variation + 2
                    low_price = base_price + variation - 1
                    close_price = base_price + variation + 1
                    klines.append(
                        [
                            timestamp,
                            open_price,
                            high_price,
                            low_price,
                            close_price,
                            1000,
                            500,
                        ]
                    )
                return klines

            def get_symbol_info(self, symbol):
                class DummySymbolInfo:
                    last_trade_price = 101.0

                return DummySymbolInfo()

        monkeypatch.setattr("streaming.base.BotTableCrud", DummyBotCrud)
        monkeypatch.setattr("streaming.base.SymbolsCrud", DummySymbolsCrud)
        monkeypatch.setattr("streaming.base.KucoinApi", DummyKucoinApi)
        monkeypatch.setattr(
            "api.exchange_apis.futures_exchange.KucoinFutures", DummyKucoinApi
        )

        # Mock get_symbol_info for KucoinFutures used in process_deal
        class DummySymbolInfo:
            last_trade_price = 101.0

        def dummy_get_symbol_info(symbol):
            return DummySymbolInfo()

        monkeypatch.setattr(
            "api.exchange_apis.futures_exchange.KucoinFutures.get_symbol_info",
            dummy_get_symbol_info,
        )

        base = BaseStreaming()

        # Freeze active pairs to a predictable list
        pairs = list(active_pairs or ["BTCUSDC", "ETHUSDC", "TESTUSDC"])
        # Include Kucoin-style dashed symbols so converted_symbol lookups succeed
        dash_pairs = []
        for pair in pairs:
            if "-" not in pair and len(pair) > 4:
                dash_pairs.append(f"{pair[:-4]}-{pair[-4:]}")
        pairs.extend(dash_pairs)
        monkeypatch.setattr(base, "active_bot_pairs", pairs, raising=False)

        # Replace active pairs after init (init used dummies returning empty list)
        return base

    def test_streaming_defaults_to_fifteen_minute_candles(self, monkeypatch):
        base = self._make_base_streaming(monkeypatch)
        assert base.interval == KucoinKlineIntervals.FIFTEEN_MINUTES

    def _make_bot(
        self,
        pair="BTCUSDC",
        position=Position.long,
        market_type=MarketType.SPOT,
    ):
        # Lightweight BotModel-like object for tests
        bot = types.SimpleNamespace()
        bot.entry_mode = "immediate"
        bot.futures_leverage = 1
        bot.id = f"test-bot-{id(bot)}"
        bot.name = "apex_aggressive_momo"
        bot.pair = pair
        bot.fiat = "USDC"
        bot.position = position
        bot.recovery_params = None
        bot.trailing = False
        bot.trailing_profit = 0.0
        bot.trailing_deviation = 0.0
        bot.stop_loss = 0.0
        bot.take_profit = 0.0
        bot.status = None
        bot.name = "test_bot"
        bot.market_type = market_type

        # Add dummy orders list to satisfy order_updates logic
        bot.orders = []

        # deal payload used by profit computation
        deal = DealModel()
        deal.base_order_size = 10
        deal.opening_price = 100.0
        deal.opening_timestamp = 0
        deal.closing_price = 0.0
        deal.current_price = 100.0
        deal.closing_timestamp = 0
        bot.deal = deal

        # methods used in error handling
        bot.add_log = lambda msg: None
        return bot

    def test_base_streaming_bot_controller_uses_short_lived_sessions(self, monkeypatch):
        base = self._make_base_streaming(monkeypatch)

        assert base.bot_controller.session is None

    def test_base_streaming_get_current_bot_includes_pending(self, monkeypatch):
        base = self._make_base_streaming(monkeypatch)
        pending_bot = BotTable(
            pair="BTCUSDC",
            status=Status.pending,
            deal=DealTable(),
            orders=[],
        )

        class CurrentBotCrud:
            def get_active_for_symbol(self, symbol):
                assert symbol == "BTCUSDC"
                return pending_bot

        base.bot_controller = CurrentBotCrud()

        bot = base.get_current_bot("BTCUSDC")

        assert bot is not None
        assert bot.pair == "BTCUSDC"
        assert bot.status == Status.pending

    def test_process_deal_futures_does_not_complete_while_position_is_open(
        self, monkeypatch
    ):
        base = self._make_base_streaming(monkeypatch, active_pairs=["BTCUSDT"])
        base.exchange = ExchangeId.KUCOIN
        sc = PositionManager(base, symbol="BTCUSDT")

        bot = self._make_bot(
            pair="BTCUSDT",
            position=Position.long,
            market_type=MarketType.FUTURES,
        )
        bot.orders = [
            OrderModel(
                order_id="tp-order-1",
                order_type="market",
                pair="BTCUSDTM",
                timestamp=int(time.time() * 1000),
                order_side="sell",
                qty=0,
                price=0,
                status=OrderStatus.NEW,
                time_in_force="GTC",
                deal_type=DealType.take_profit,
            )
        ]

        monkeypatch.setattr(
            BaseStreaming,
            "get_current_bot",
            lambda self, symbol: bot,
        )

        base.bot_controller.update_order = lambda order: order
        base.bot_controller.save = lambda *args, **kwargs: (
            base.bot_controller.saved.append(
                kwargs.get("data") if "data" in kwargs else args[0]
            )
        )
        base.futures_api.get_order = lambda symbol, order_id=None, **kwargs: (
            _exchange_order(
                order_id,
                status=OrderStatus.FILLED,
                symbol=symbol,
                filled_size=70,
                avg_price=1.267,
                price=1.267,
                created_at=int(time.time() * 1000),
                is_active=False,
            )
        )
        base.futures_api.get_position = lambda symbol: _position(2, symbol)

        class FakeExecution:
            def __init__(self, bot, controller, **kwargs):
                self.active_bot = bot
                self.exchange_symbol = contract_symbol(bot)
                self.controller = controller
                self.bot_crud = types.SimpleNamespace(
                    delete_order=lambda **kwargs: None
                )
                self.price_precision = 4
                self.symbol_info = types.SimpleNamespace(qty_precision=4)
                self.cancel_current_sl = lambda: None
                self.backfill_position_from_fills = lambda: self.active_bot

        class FakeLifecycle:
            def __init__(self, execution, base_streaming):
                self.execution = execution
                self.base_streaming = base_streaming

            def process_tick(self):
                fp = cast(Any, FuturesPosition.__new__(FuturesPosition))
                fp.base_streaming = base
                fp.execution = self.execution
                fp.price_precision = 4
                fp.qty_precision = 4
                return FuturesPosition.order_updates(fp)

        monkeypatch.setattr(
            "streaming.position_manager.FuturesPositionDeal", FakeExecution
        )
        monkeypatch.setattr("streaming.position_manager.Lifecycle", FakeLifecycle)

        sc.process_deal()

        assert bot.deal.closing_price == 0
        assert bot.status != Status.completed

    def test_process_deal_futures_uses_backfill_when_position_missing(
        self, monkeypatch
    ):
        base = self._make_base_streaming(monkeypatch, active_pairs=["BTCUSDT"])
        base.exchange = ExchangeId.KUCOIN
        sc = PositionManager(base, symbol="BTCUSDT")

        bot = self._make_bot(
            pair="BTCUSDT",
            position=Position.long,
            market_type=MarketType.FUTURES,
        )
        bot.orders = [
            OrderModel(
                order_id="tp-order-2",
                order_type="market",
                pair="BTCUSDTM",
                timestamp=int(time.time() * 1000),
                order_side="sell",
                qty=0,
                price=0,
                status=OrderStatus.NEW,
                time_in_force="GTC",
                deal_type=DealType.take_profit,
            )
        ]

        monkeypatch.setattr(
            BaseStreaming,
            "get_current_bot",
            lambda self, symbol: bot,
        )

        base.bot_controller.update_order = lambda order: order
        base.bot_controller.save = lambda *args, **kwargs: (
            base.bot_controller.saved.append(
                kwargs.get("data") if "data" in kwargs else args[0]
            )
        )
        base.futures_api.get_order = lambda symbol, order_id=None, **kwargs: (
            _exchange_order(
                order_id,
                status=OrderStatus.FILLED,
                symbol=symbol,
                filled_size=70,
                avg_price=1.267,
                price=1.267,
                created_at=int(time.time() * 1000),
                is_active=False,
            )
        )
        base.futures_api.get_position = lambda symbol: None

        backfill_called = {"value": False}

        class FakeExecution(FuturesPositionDeal):
            def __init__(self, bot, controller, **kwargs):
                stub = cast(Any, self)
                stub.active_bot = bot
                stub.exchange_symbol = contract_symbol(bot)
                stub.controller = controller
                stub.bot_crud = types.SimpleNamespace(
                    delete_order=lambda **kwargs: None
                )
                stub.price_precision = 4
                stub.symbol_info = types.SimpleNamespace(qty_precision=4)
                stub.cancel_current_sl = lambda: None
                stub.cleanup_native_protection_after_close = lambda: True
                stub.matching_exchange_fill_timestamp = lambda order, **kwargs: (
                    order.timestamp
                )

                def backfill():
                    backfill_called["value"] = True
                    self.active_bot.deal.closing_price = 1.267
                    self.active_bot.deal.closing_qty = 70
                    self.active_bot.deal.closing_timestamp = int(time.time() * 1000)
                    self.active_bot.status = Status.completed
                    return self.active_bot

                stub.backfill_position_from_fills = backfill

        class FakeLifecycle:
            def __init__(self, execution, base_streaming):
                self.execution = execution
                self.base_streaming = base_streaming

            def process_tick(self):
                fp = cast(Any, FuturesPosition.__new__(FuturesPosition))
                fp.base_streaming = base
                fp.execution = self.execution
                fp.price_precision = 4
                fp.qty_precision = 4
                return FuturesPosition.order_updates(fp)

        monkeypatch.setattr(
            "streaming.position_manager.FuturesPositionDeal", FakeExecution
        )
        monkeypatch.setattr("streaming.position_manager.Lifecycle", FakeLifecycle)

        sc.process_deal()

        assert backfill_called["value"] is False
        assert bot.status == Status.completed
        assert bot.deal.closing_price > 0
        assert bot.deal.closing_qty == 70

    def test_futures_order_updates_does_not_expire_protective_stop(self, monkeypatch):
        base = self._make_base_streaming(monkeypatch, active_pairs=["BTCUSDT"])
        base.exchange = ExchangeId.KUCOIN
        base.interval = types.SimpleNamespace(get_ms=lambda: 15 * 60 * 1000)

        bot = self._make_bot(
            pair="BTCUSDT",
            position=Position.long,
            market_type=MarketType.FUTURES,
        )
        bot.orders = [
            OrderModel(
                order_id="trail-stop-1",
                order_type="market",
                pair="BTCUSDTM",
                timestamp=int(time.time() * 1000) - (60 * 60 * 1000),
                order_side="sell",
                qty=116,
                price=0.0713,
                status=OrderStatus.NEW,
                time_in_force="GTC",
                deal_type=DealType.trailing_profit,
            )
        ]

        deleted: list[str] = []
        saved: list[Any] = []
        updated: list[OrderModel] = []

        base.futures_api.get_order = lambda symbol, order_id=None, **kwargs: (
            _exchange_order(
                order_id,
                symbol=symbol,
                created_at=int(time.time() * 1000),
                is_active=True,
            )
        )
        base.bot_controller.update_order = lambda order: updated.append(order)
        base.bot_controller.save = lambda *args, **kwargs: saved.append(
            kwargs.get("data") if "data" in kwargs else args[0]
        )

        fp = cast(Any, FuturesPosition.__new__(FuturesPosition))
        fp.base_streaming = base
        fp.price_precision = 4
        fp.qty_precision = 4
        fp.execution = types.SimpleNamespace(
            exchange_symbol=contract_symbol(bot),
            active_bot=bot,
            controller=base.bot_controller,
            bot_crud=types.SimpleNamespace(
                delete_order=lambda order_id, bot_id: deleted.append(order_id)
            ),
            cancel_current_sl=lambda: deleted.append("cancel_current_sl"),
        )

        FuturesPosition.order_updates(fp)

        assert deleted == []
        assert updated == []
        assert saved == []
        assert bot.orders[0].qty == 116

    def test_futures_stop_completion_uses_exchange_fill_timestamp(self, monkeypatch):
        base = self._make_base_streaming(monkeypatch, active_pairs=["ONUSDT"])
        base.exchange = ExchangeId.KUCOIN
        base.interval = types.SimpleNamespace(get_ms=lambda: 15 * 60 * 1000)
        created_at = int(time.time() * 1000) - 30 * 60 * 1000
        filled_at = int(time.time() * 1000) - 5_000

        bot = self._make_bot(
            pair="ONUSDT",
            position=Position.long,
            market_type=MarketType.FUTURES,
        )
        bot.status = Status.active
        bot.orders = [
            OrderModel(
                order_id="native-stop-fill",
                order_type="market",
                pair="ONUSDTM",
                timestamp=created_at,
                order_side="sell",
                qty=4,
                price=0,
                status=OrderStatus.NEW,
                time_in_force="GTC",
                deal_type=DealType.stop_loss,
            )
        ]

        base.futures_api.get_order = lambda symbol, order_id=None, **kwargs: (
            _exchange_order(
                order_id,
                status=OrderStatus.FILLED,
                symbol=symbol,
                filled_size=4,
                avg_price=0.1754,
                created_at=created_at,
                is_active=False,
            )
        )
        base.futures_api.get_position = lambda symbol: None
        base.bot_controller.update_order = lambda order: order
        base.bot_controller.save = lambda *args, **kwargs: (
            kwargs.get("data") if "data" in kwargs else args[0]
        )

        fp = cast(Any, FuturesPosition.__new__(FuturesPosition))
        fp.base_streaming = base
        fp.price_precision = 4
        fp.qty_precision = 4
        fp.execution = cast(Any, object.__new__(FuturesPositionDeal))
        fp.execution.__dict__.update(
            active_bot=bot,
            exchange_symbol=contract_symbol(bot),
            controller=base.bot_controller,
            bot_crud=types.SimpleNamespace(delete_order=lambda **kwargs: None),
            backfill_position_from_fills=lambda: bot,
            cleanup_native_protection_after_close=lambda: True,
            matching_exchange_fill_timestamp=lambda order, **kwargs: filled_at,
        )

        FuturesPosition.order_updates(fp)

        assert bot.status == Status.completed
        assert bot.deal.closing_price == 0.1754
        assert bot.deal.closing_timestamp == filled_at

    @pytest.mark.parametrize(
        "entry_mode, exchange_status",
        [
            (EntryMode.immediate, "open"),
            (EntryMode.conditional_limit, "open"),
            (EntryMode.conditional_limit, "canceled"),
            (EntryMode.conditional_limit, "expired"),
        ],
    )
    def test_futures_order_updates_expires_aged_pending_base_order(
        self, monkeypatch, entry_mode, exchange_status
    ):
        base = self._make_base_streaming(monkeypatch, active_pairs=["MEMEUSDT"])
        base.exchange = ExchangeId.KUCOIN
        base.interval = types.SimpleNamespace(get_ms=lambda: 15 * 60 * 1000)

        bot = self._make_bot(
            pair="MEMEUSDT",
            position=Position.long,
            market_type=MarketType.FUTURES,
        )
        bot.id = "meme-bot"
        bot.status = Status.pending
        bot.entry_mode = entry_mode
        bot.entry_expires_at = int(time.time() * 1000) - 1000
        bot.deal.opening_price = 0
        logs: list[str] = []
        bot.add_log = lambda msg: logs.append(msg)
        bot.orders = [
            OrderModel(
                order_id="455559324140359680",
                order_type="limit",
                pair="MEMEUSDTM",
                timestamp=int(time.time() * 1000) - (6 * 60 * 1000),
                order_side="buy",
                qty=0,
                price=0.000611,
                status=OrderStatus.NEW,
                time_in_force="GTC",
                deal_type=DealType.base_order,
            )
        ]

        deleted: list[str] = []
        deleted_bots: list[str] = []
        canceled_futures_orders: list[str] = []
        canceled_stop_orders: list[str] = []
        saved: list[Any] = []

        retrieve_calls: list[str] = []

        # "open" is KuCoin's resting order; "canceled" is its "done" without a
        # fill; "expired" is the neutral status for an order the exchange
        # expired itself.
        statuses = {
            "open": OrderStatus.NEW,
            "canceled": OrderStatus.CANCELED,
            "expired": OrderStatus.EXPIRED,
        }
        system_order_statuses = iter([exchange_status, "canceled"])

        base.futures_api.get_order = lambda symbol, order_id=None, **kwargs: (
            _exchange_order(
                order_id,
                status=statuses[next(system_order_statuses)],
                symbol=symbol,
                side=OrderSide.buy,
                size=1,
                price=0.000611,
                created_at=bot.orders[0].timestamp,
            )
        )
        base.futures_api.get_position = lambda symbol: None
        base.futures_api.cancel_order = lambda symbol, order_id: record(
            canceled_futures_orders, [order_id], True
        )
        base.futures_api.cancel_protective_orders = lambda symbol, order_ids: record(
            canceled_stop_orders, order_ids, order_ids
        )
        base.bot_controller.delete = lambda ids: deleted_bots.extend(ids)
        base.bot_controller.update_order = lambda order: retrieve_calls.append(
            order.order_id
        )
        base.bot_controller.save = lambda *args, **kwargs: saved.append(
            kwargs.get("data") if "data" in kwargs else args[0]
        )

        fp = cast(Any, FuturesPosition.__new__(FuturesPosition))
        fp.base_streaming = base
        fp.price_precision = 6
        fp.qty_precision = 0
        fp.execution = types.SimpleNamespace(
            exchange_symbol=contract_symbol(bot),
            active_bot=bot,
            controller=base.bot_controller,
            bot_crud=types.SimpleNamespace(
                delete_order=lambda order_id, bot_id: deleted.append(order_id)
            ),
            cancel_current_sl=lambda: deleted.append("cancel_current_sl"),
            _actual_fill=lambda order: (0, 0),
        )

        FuturesPosition.order_updates(fp)

        assert canceled_futures_orders == (
            ["455559324140359680"] if exchange_status == "open" else []
        )
        assert canceled_stop_orders == []
        assert deleted == []
        if entry_mode == EntryMode.conditional_limit:
            assert bot.status == Status.inactive
            assert deleted_bots == []
            assert any("bot set to inactive" in log for log in logs)
            assert saved == [bot]
            assert bot.orders[0].status == (
                OrderStatus.CANCELED
                if exchange_status == "canceled"
                else OrderStatus.EXPIRED
            )
            assert retrieve_calls == []
        else:
            assert bot.status == Status.error
            assert deleted_bots == []
            assert retrieve_calls == ["455559324140359680"]
            assert saved == [bot]
            assert bot.orders[0].status == OrderStatus.EXPIRED
            assert any("expired after 5 minutes without fill" in log for log in logs)

    def test_repriced_entry_expires_from_original_pending_timestamp(self):
        interval_ms = 15 * 60 * 1000
        bot = self._make_bot(
            pair="DOTUSDTM",
            position=Position.long,
            market_type=MarketType.FUTURES,
        )
        bot.name = "top_gainer_early_momentum"
        bot.status = Status.pending
        bot.deal.opening_price = 0
        bot.deal.opening_timestamp = 1
        replacement_order = OrderModel(
            order_id="replacement-entry",
            order_type="limit",
            pair="DOTUSDTM",
            timestamp=interval_ms - 10_000,
            order_side="buy",
            qty=0,
            price=1.06,
            status=OrderStatus.NEW,
            time_in_force="GTC",
            deal_type=DealType.base_order,
        )

        fp = cast(Any, FuturesPosition.__new__(FuturesPosition))
        fp.base_streaming = types.SimpleNamespace(
            interval=types.SimpleNamespace(get_ms=lambda: interval_ms)
        )
        fp.execution = types.SimpleNamespace(
            active_bot=bot, exchange_symbol=contract_symbol(bot)
        )

        assert fp.is_pending_base_entry_expired(
            replacement_order,
            now_ms=interval_ms + 2,
        )

    def test_missing_pending_entry_activates_when_exact_fill_is_confirmed(
        self, monkeypatch
    ):
        base = self._make_base_streaming(monkeypatch, active_pairs=["UAIUSDT"])
        base.exchange = ExchangeId.KUCOIN
        base.interval = types.SimpleNamespace(get_ms=lambda: 15 * 60 * 1000)

        bot = self._make_bot(
            pair="UAIUSDT",
            position=Position.long,
            market_type=MarketType.FUTURES,
        )
        bot.id = "41b32505-2ac5-4ddf-95ca-5fd522898ef2"
        bot.status = Status.pending
        bot.deal.opening_price = 0
        bot.deal.opening_qty = 0
        bot.deal.opening_timestamp = 0
        logs: list[str] = []
        bot.add_log = lambda msg: logs.append(msg)
        bot.orders = [
            OrderModel(
                order_id="486282655340449792",
                order_type="limit",
                pair="UAIUSDTM",
                timestamp=1788752021728,
                order_side="buy",
                qty=0,
                price=0.671,
                status=OrderStatus.NEW,
                time_in_force="GTC",
                deal_type=DealType.base_order,
            )
        ]

        canceled: list[str] = []
        updated: list[OrderModel] = []
        saved: list[Any] = []

        # None is KuCoin's "order not found".
        base.futures_api.get_order = lambda symbol, order_id=None, **kwargs: None
        base.futures_api.get_position = lambda symbol: _position(1, symbol)
        base.bot_controller.update_order = lambda order: updated.append(order)
        base.bot_controller.save = lambda *args, **kwargs: saved.append(
            kwargs.get("data") if "data" in kwargs else args[0]
        )

        def open_deal():
            bot.status = Status.active
            return bot

        fp = cast(Any, FuturesPosition.__new__(FuturesPosition))
        fp.base_streaming = base
        fp.price_precision = 5
        fp.qty_precision = 0
        fp.execution = types.SimpleNamespace(
            exchange_symbol=contract_symbol(bot),
            active_bot=bot,
            controller=base.bot_controller,
            bot_crud=types.SimpleNamespace(),
            cancel_current_sl=lambda: canceled.append("cancel_current_sl"),
            _actual_fill=lambda order: (1, 0.67318),
            open_deal=open_deal,
        )

        FuturesPosition.order_updates(fp)

        assert bot.status == Status.active
        assert bot.deal.opening_price == 0.67318
        assert bot.deal.opening_qty == 1
        assert bot.deal.opening_timestamp == 1788752021728
        assert bot.orders[0].status == OrderStatus.FILLED
        assert bot.orders[0].qty == 1
        assert bot.orders[0].price == 0.67318
        assert updated == [bot.orders[0]]
        assert saved == [bot]
        assert canceled == []
        assert any("fill was confirmed" in log for log in logs)

    def test_single_missing_pending_entry_response_keeps_zero_position_bot_pending(
        self, monkeypatch
    ):
        base = self._make_base_streaming(monkeypatch, active_pairs=["UAIUSDT"])
        base.exchange = ExchangeId.KUCOIN
        base.interval = types.SimpleNamespace(get_ms=lambda: 15 * 60 * 1000)

        bot = self._make_bot(
            pair="UAIUSDT",
            position=Position.long,
            market_type=MarketType.FUTURES,
        )
        bot.id = "pending-uai-bot"
        bot.status = Status.pending
        bot.deal.opening_price = 0
        bot.orders = [
            OrderModel(
                order_id="missing-entry",
                order_type="limit",
                pair="UAIUSDTM",
                timestamp=int(time.time() * 1000),
                order_side="buy",
                qty=0,
                price=0.671,
                status=OrderStatus.NEW,
                time_in_force="GTC",
                deal_type=DealType.base_order,
            )
        ]

        canceled: list[str] = []
        updated: list[OrderModel] = []
        saved: list[Any] = []

        # None is KuCoin's "order not found".
        base.futures_api.get_order = lambda symbol, order_id=None, **kwargs: None
        base.futures_api.get_position = lambda symbol: None
        base.bot_controller.update_order = lambda order: updated.append(order)
        base.bot_controller.save = lambda *args, **kwargs: saved.append(
            kwargs.get("data") if "data" in kwargs else args[0]
        )

        fp = cast(Any, FuturesPosition.__new__(FuturesPosition))
        fp.base_streaming = base
        fp.price_precision = 5
        fp.qty_precision = 0
        fp.execution = types.SimpleNamespace(
            exchange_symbol=contract_symbol(bot),
            active_bot=bot,
            controller=base.bot_controller,
            bot_crud=types.SimpleNamespace(),
            cancel_current_sl=lambda: canceled.append("cancel_current_sl"),
            _actual_fill=lambda order: (0, 0),
        )

        FuturesPosition.order_updates(fp)

        assert bot.status == Status.pending
        assert bot.orders[0].status == OrderStatus.NEW
        assert updated == []
        assert saved == []
        assert canceled == []

    def test_terminal_entry_without_fills_stays_pending_while_position_is_live(
        self, monkeypatch
    ):
        base = self._make_base_streaming(monkeypatch, active_pairs=["UAIUSDT"])
        base.exchange = ExchangeId.KUCOIN
        base.interval = types.SimpleNamespace(get_ms=lambda: 15 * 60 * 1000)

        bot = self._make_bot(
            pair="UAIUSDT",
            position=Position.long,
            market_type=MarketType.FUTURES,
        )
        bot.id = "live-position-uai-bot"
        bot.status = Status.pending
        bot.deal.opening_price = 0
        bot.orders = [
            OrderModel(
                order_id="terminal-entry",
                order_type="limit",
                pair="UAIUSDTM",
                timestamp=int(time.time() * 1000),
                order_side="buy",
                qty=0,
                price=0.671,
                status=OrderStatus.NEW,
                time_in_force="GTC",
                deal_type=DealType.base_order,
            )
        ]

        updated: list[OrderModel] = []
        saved: list[Any] = []

        # KuCoin "done" without a fill.
        base.futures_api.get_order = lambda symbol, order_id=None, **kwargs: (
            _exchange_order(
                order_id,
                status=OrderStatus.CANCELED,
                symbol=symbol,
                side=OrderSide.buy,
                size=1,
                price=0.671,
                created_at=bot.orders[0].timestamp,
                is_active=False,
            )
        )
        base.futures_api.get_position = lambda symbol: _position(1, symbol)
        base.bot_controller.update_order = lambda order: updated.append(order)
        base.bot_controller.save = lambda *args, **kwargs: saved.append(
            kwargs.get("data") if "data" in kwargs else args[0]
        )

        fp = cast(Any, FuturesPosition.__new__(FuturesPosition))
        fp.base_streaming = base
        fp.price_precision = 5
        fp.qty_precision = 0
        fp.execution = types.SimpleNamespace(
            exchange_symbol=contract_symbol(bot),
            active_bot=bot,
            controller=base.bot_controller,
            _actual_fill=lambda order: (0, 0),
        )

        FuturesPosition.order_updates(fp)

        assert bot.status == Status.pending
        assert bot.orders[0].status == OrderStatus.NEW
        assert updated == []
        assert saved == []

    def test_pending_entry_cancel_uses_pybinbot_standard_cancel_before_stop_cancel(
        self, monkeypatch
    ):
        base = self._make_base_streaming(monkeypatch, active_pairs=["MEMEUSDT"])
        bot = self._make_bot(
            pair="MEMEUSDT",
            position=Position.long,
            market_type=MarketType.FUTURES,
        )
        order = OrderModel(
            order_id="entry-order-1",
            order_type="limit",
            pair="MEMEUSDTM",
            timestamp=int(time.time() * 1000) - (6 * 60 * 1000),
            order_side="buy",
            qty=0,
            price=0.000611,
            status=OrderStatus.NEW,
            time_in_force="GTC",
            deal_type=DealType.base_order,
        )
        bot.orders = [order]

        canceled_futures_orders: list[str] = []
        canceled_stop_orders: list[str] = []

        base.futures_api = types.SimpleNamespace(
            cancel_order=lambda symbol, order_id: record(
                canceled_futures_orders, [order_id], True
            ),
            get_order=lambda symbol, order_id=None, **kwargs: None,
            cancel_protective_orders=lambda symbol, order_ids: record(
                canceled_stop_orders, order_ids, order_ids
            ),
        )

        fp = cast(Any, FuturesPosition.__new__(FuturesPosition))
        fp.base_streaming = base
        fp.execution = types.SimpleNamespace(
            active_bot=bot, exchange_symbol=contract_symbol(bot)
        )

        assert not fp._cancel_pending_entry_and_confirm_unfilled(order, "MEMEUSDTM", "")

        assert canceled_futures_orders == ["entry-order-1"]
        assert canceled_stop_orders == []

    def test_futures_order_updates_does_not_cancel_live_stops_for_missing_protective_order(
        self, monkeypatch
    ):
        base = self._make_base_streaming(monkeypatch, active_pairs=["BTCUSDT"])
        base.exchange = ExchangeId.KUCOIN
        base.interval = types.SimpleNamespace(get_ms=lambda: 15 * 60 * 1000)

        bot = self._make_bot(
            pair="BTCUSDT",
            position=Position.long,
            market_type=MarketType.FUTURES,
        )
        bot.id = "bot-1"
        bot.orders = [
            OrderModel(
                order_id="missing-trail-stop",
                order_type="market",
                pair="BTCUSDTM",
                timestamp=int(time.time() * 1000) - (60 * 60 * 1000),
                order_side="sell",
                qty=116,
                price=0.0713,
                status=OrderStatus.NEW,
                time_in_force="GTC",
                deal_type=DealType.trailing_profit,
            )
        ]

        deleted: list[str] = []
        saved: list[Any] = []

        # None is KuCoin's "order not found".
        base.futures_api.get_order = lambda symbol, order_id=None, **kwargs: None
        base.futures_api.get_order_execution = lambda order_id, symbol: (
            0,
            0,
            0,
        )
        base.bot_controller.save = lambda *args, **kwargs: saved.append(
            kwargs.get("data") if "data" in kwargs else args[0]
        )

        fp = cast(Any, FuturesPosition.__new__(FuturesPosition))
        fp.base_streaming = base
        fp.price_precision = 4
        fp.qty_precision = 4
        fp.execution = types.SimpleNamespace(
            exchange_symbol=contract_symbol(bot),
            active_bot=bot,
            controller=base.bot_controller,
            bot_crud=types.SimpleNamespace(
                delete_order=lambda order_id, bot_id: deleted.append(order_id)
            ),
            cancel_current_sl=lambda: deleted.append("cancel_current_sl"),
        )

        FuturesPosition.order_updates(fp)

        assert deleted == []
        assert [order.order_id for order in bot.orders] == ["missing-trail-stop"]
        assert saved == [bot]
