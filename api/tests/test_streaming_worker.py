import asyncio
import signal
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from pybinbot import ExchangeId

from api.databases.tables.autotrade_table import AutotradeTable
from streaming import main


@pytest.mark.asyncio
async def test_position_worker_handles_shutdown_while_exchange_work_blocks(monkeypatch):
    started = Event()
    finished = Event()
    signals = {}
    thread_ids = []
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(
        loop, "add_signal_handler", lambda sig, cb: signals.update({sig: cb})
    )
    removed = Mock()
    monkeypatch.setattr(loop, "remove_signal_handler", removed)

    def positions(stop):
        thread_ids.append(get_ident())
        started.set()
        assert stop.wait(2)
        finished.set()

    monkeypatch.setattr(main, "run_positions", positions)
    task = asyncio.create_task(main.run_worker())
    assert await asyncio.to_thread(started.wait, 1)
    signals[signal.SIGTERM]()
    await asyncio.wait_for(task, 3)

    assert finished.is_set()
    assert thread_ids[0] != get_ident()
    assert removed.call_count == 2


@pytest.mark.asyncio
async def test_position_worker_releases_signal_handlers_on_failure(monkeypatch):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "add_signal_handler", Mock())
    removed = Mock()
    monkeypatch.setattr(loop, "remove_signal_handler", removed)
    stops = []

    def positions(stop):
        stops.append(stop)
        raise RuntimeError("Position sweep failed")

    monkeypatch.setattr(main, "run_positions", positions)
    with pytest.raises(RuntimeError, match="Position sweep failed"):
        await asyncio.wait_for(main.run_worker(), 2)
    assert stops[0].is_set()
    assert removed.call_count == 2


def test_quiet_position_sweeps_refresh_health_and_shutdown_interrupts_sleep(
    monkeypatch,
):
    from streaming import position_manager

    stop = Event()
    base = Mock(active_bot_pairs=[])
    base.settings_changed.return_value = False
    base.get_all_active_pairs.side_effect = stop.set
    monkeypatch.setattr(position_manager, "BaseStreaming", Mock(return_value=base))
    heartbeat = Mock()
    monkeypatch.setattr(main, "touch_heartbeat", heartbeat)

    main.run_positions(stop)

    base.get_all_active_pairs.assert_called_once()
    heartbeat.assert_called_once()


def test_an_exchange_switch_rebuilds_the_clients_before_new_bots(monkeypatch):
    from streaming import position_manager

    stop = Event()
    kucoin = Mock(active_bot_pairs=[])
    kucoin.settings_changed.return_value = True
    hyperliquid = Mock(active_bot_pairs=[])
    hyperliquid.settings_changed.return_value = False
    hyperliquid.get_all_active_pairs.side_effect = stop.set
    monkeypatch.setattr(
        position_manager, "BaseStreaming", Mock(side_effect=[kucoin, hyperliquid])
    )
    monkeypatch.setattr(main, "touch_heartbeat", Mock())
    monkeypatch.setattr(main, "SWEEP_INTERVAL_SECONDS", 0)

    main.run_positions(stop)

    kucoin.get_all_active_pairs.assert_not_called()
    kucoin.swing_protection_feed.close.assert_called_once()
    hyperliquid.get_all_active_pairs.assert_called_once()


@pytest.mark.parametrize(
    "exchange, fiat, changed",
    [
        ("kucoin", "USDT", False),
        ("hyperliquid", "USDC", True),
        ("kucoin", "USDC", True),
    ],
)
def test_settings_changed_compares_the_exchange_and_fiat(exchange, fiat, changed):
    from streaming.base import BaseStreaming

    base = object.__new__(BaseStreaming)
    base.exchange = ExchangeId.KUCOIN
    base.autotrade_settings = AutotradeTable(exchange_id=ExchangeId.KUCOIN, fiat="USDT")
    base.autotrade_crud = Mock()
    base.autotrade_crud.get_settings.return_value = AutotradeTable(
        exchange_id=ExchangeId(exchange), fiat=fiat
    )

    assert base.settings_changed() is changed


def run_failing_sweeps(
    monkeypatch, outcomes: list[bool], *, telegram_down: bool = False
):
    """Sweep STRKUSDTM once per outcome: True means the symbol fails."""
    from api.grid_ladders import lifecycle as grid_lifecycle
    from streaming import position_manager

    stop = Event()
    bot = SimpleNamespace(id="bot-1", name="agent")
    base = Mock(
        active_bot_pairs=["STRKUSDTM", "KOMAUSDTM"],
        alert_prefix="",
        bot_page="bots/futures/edit",
    )
    base.get_current_bot.return_value = bot
    base.settings_changed.return_value = False
    base.config.frontend_domain = "https://terminal.example/"
    if telegram_down:
        base.telegram_delivery.send_once.side_effect = OSError("network down")
    sweeps = iter(outcomes)
    current: dict[str, bool] = {}
    processed: list[str] = []

    def next_sweep():
        try:
            current["fails"] = next(sweeps)
        except StopIteration:
            stop.set()

    base.get_all_active_pairs.side_effect = next_sweep
    current["fails"] = next(sweeps)
    monkeypatch.setattr(position_manager, "BaseStreaming", Mock(return_value=base))

    class Manager:
        def __init__(self, _base, symbol):
            self.symbol = symbol

        def process_deal(self):
            if self.symbol == "STRKUSDTM" and current["fails"]:
                raise RuntimeError("Unexpected order payload")
            processed.append(self.symbol)

    monkeypatch.setattr(position_manager, "PositionManager", Manager)
    monkeypatch.setattr(grid_lifecycle, "GridLadderLifecycle", Mock())
    monkeypatch.setattr("api.databases.utils.get_db_session", MagicMock())
    monkeypatch.setattr(main, "touch_heartbeat", Mock())
    monkeypatch.setattr(main, "SWEEP_INTERVAL_SECONDS", 0)

    main.run_positions(stop)
    return base, bot, processed


def test_failing_symbol_does_not_stop_the_sweep_for_other_bots(monkeypatch):
    base, bot, processed = run_failing_sweeps(monkeypatch, [True])

    assert processed == ["KOMAUSDTM"]
    base.bot_controller.update_logs.assert_called_once_with(
        "Streaming failed: RuntimeError: Unexpected order payload", bot
    )
    base.telegram_delivery.send_once.assert_called_once_with(
        "<strong>agent</strong> #STRKUSDTM\n"
        "Streaming failed: RuntimeError: Unexpected order payload\n"
        '<a href="https://terminal.example/bots/futures/edit/bot-1">Dashboard</a>'
    )


def test_a_repeating_failure_alerts_once_until_the_symbol_recovers(monkeypatch):
    base, _, processed = run_failing_sweeps(
        monkeypatch, [True, True, False, True, True]
    )

    assert processed.count("STRKUSDTM") == 1
    assert base.bot_controller.update_logs.call_count == 2
    assert base.telegram_delivery.send_once.call_count == 2


def test_failure_reporting_errors_do_not_stop_the_sweep(monkeypatch):
    base, _, processed = run_failing_sweeps(monkeypatch, [True], telegram_down=True)

    assert processed == ["KOMAUSDTM"]
    base.get_all_active_pairs.assert_called_once()
