import asyncio
import signal
from types import SimpleNamespace
from contextlib import asynccontextmanager
from threading import Event, get_ident
from unittest.mock import MagicMock, Mock

import pytest

from streaming import cvd, main
from streaming.cvd import collector, storage


@pytest.mark.asyncio
async def test_collector_runs_during_blocking_position_work_and_both_stop(monkeypatch):
    positions_started = Event()
    positions_finished = Event()
    signals = {}
    thread_ids = {}
    checkpoints = []
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(
        loop, "add_signal_handler", lambda sig, cb: signals.update({sig: cb})
    )
    removed = Mock()
    monkeypatch.setattr(loop, "remove_signal_handler", removed)

    def positions(stop):
        thread_ids["positions"] = get_ident()
        positions_started.set()
        assert stop.wait(2), "Worker shutdown did not reach position management"
        positions_finished.set()

    async def collect(stop):
        thread_ids["collector"] = get_ident()
        assert await asyncio.to_thread(positions_started.wait, 1)
        checkpoints.append("collecting while positions wait")
        signals[signal.SIGTERM]()
        assert stop.is_set()
        await asyncio.sleep(0)
        checkpoints.append("final partial checkpoint")

    monkeypatch.setattr(main, "run_positions", positions)
    monkeypatch.setattr(cvd, "run", collect)
    await asyncio.wait_for(main.run_worker(), 3)

    assert positions_finished.is_set()
    assert thread_ids["collector"] == get_ident()
    assert thread_ids["positions"] != thread_ids["collector"]
    assert checkpoints == [
        "collecting while positions wait",
        "final partial checkpoint",
    ]
    assert set(signals) == {signal.SIGTERM, signal.SIGINT}
    assert removed.call_count == 2


@pytest.mark.asyncio
async def test_collector_failures_retry_with_backoff_without_stopping_positions(
    monkeypatch,
):
    stop = asyncio.Event()
    attempts: list[int] = []
    delays = []

    async def collect(shared_stop):
        assert shared_stop is stop
        attempts.append(len(attempts) + 1)
        if len(attempts) < 3:
            raise RuntimeError("Owner connection lost")
        shared_stop.set()

    async def retry_wait(awaitable, timeout):
        delays.append(timeout)
        awaitable.close()
        await asyncio.sleep(0)
        raise TimeoutError

    monkeypatch.setattr(cvd, "run", collect)
    monkeypatch.setattr(main.random, "uniform", lambda *_: 0.25)
    monkeypatch.setattr(main.asyncio, "wait_for", retry_wait)
    await main.supervise_cvd(stop)

    assert attempts == [1, 2, 3]
    assert delays == [2.25, 4.25]


@pytest.mark.asyncio
async def test_shutdown_interrupts_collector_restart_backoff(monkeypatch):
    stop = asyncio.Event()
    attempts: list[int] = []

    async def collect(shared_stop):
        attempts.append(1)
        asyncio.get_running_loop().call_soon(shared_stop.set)
        raise RuntimeError("Database unavailable")

    monkeypatch.setattr(cvd, "run", collect)
    await asyncio.wait_for(main.supervise_cvd(stop), 1)
    assert attempts == [1]


@pytest.mark.asyncio
async def test_position_failure_stops_worker_and_cancels_collection(monkeypatch):
    collecting = Event()
    collector_stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "add_signal_handler", Mock())
    monkeypatch.setattr(loop, "remove_signal_handler", Mock())

    def positions(stop):
        assert collecting.wait(1)
        raise RuntimeError("Position sweep failed")

    async def collect(stop):
        collecting.set()
        try:
            await stop.wait()
        finally:
            collector_stopped.set()

    monkeypatch.setattr(main, "run_positions", positions)
    monkeypatch.setattr(cvd, "run", collect)
    with pytest.raises(ExceptionGroup, match="unhandled errors") as caught:
        await asyncio.wait_for(main.run_worker(), 2)
    assert str(caught.value.exceptions[0]) == "Position sweep failed"
    assert collector_stopped.is_set()


def test_quiet_position_sweeps_refresh_health_and_shutdown_interrupts_sleep(
    monkeypatch,
):
    from streaming import position_manager

    stop = Event()
    base = Mock(active_bot_pairs=[])
    base.get_all_active_pairs.side_effect = stop.set
    monkeypatch.setattr(position_manager, "BaseStreaming", Mock(return_value=base))
    heartbeat = Mock()
    monkeypatch.setattr(main, "touch_heartbeat", heartbeat)

    main.run_positions(stop)

    base.get_all_active_pairs.assert_called_once()
    heartbeat.assert_called_once()


def run_failing_sweeps(
    monkeypatch, outcomes: list[bool], *, telegram_down: bool = False
):
    """Sweep STRKUSDTM once per outcome: True means the symbol fails."""
    from api.grid_ladders import lifecycle as grid_lifecycle
    from streaming import position_manager

    stop = Event()
    bot = SimpleNamespace(id="bot-1", name="agent")
    base = Mock(active_bot_pairs=["STRKUSDTM", "KOMAUSDTM"])
    base.get_current_bot.return_value = bot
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


@pytest.mark.asyncio
async def test_embedded_collector_uses_worker_shutdown_and_flushes_final_checkpoint(
    monkeypatch,
):
    stop = asyncio.Event()
    connection = Mock(invalidated=False)
    persisted = []
    loop = asyncio.get_running_loop()

    @asynccontextmanager
    async def owner():
        yield connection

    def persist(owner_connection, snapshot, now):
        assert owner_connection is connection
        persisted.append(snapshot)
        loop.call_soon_threadsafe(stop.set)

    monkeypatch.setattr(collector, "owner_connection", owner)

    async def stream(symbols, stop_event, on_message, on_disconnect):
        await stop_event.wait()

    monkeypatch.setattr(collector, "load_contracts", lambda: {"SOLUSDTM": 0.1})
    monkeypatch.setattr(collector, "stream_executions", stream)
    monkeypatch.setattr(collector, "restore", Mock())
    monkeypatch.setattr(collector, "persist", persist)

    await asyncio.wait_for(cvd.run(stop), 2)

    assert len(persisted) == 2  # Regular flush, then graceful final checkpoint.
    assert persisted[0][0]["symbol"] == "SOLUSDTM"
    assert persisted[0][0]["covered"] is False  # Never acknowledged.
    assert persisted[1][0]["finalized"] is False


@pytest.mark.asyncio
async def test_database_ownership_does_not_block_worker_event_loop(monkeypatch):
    connecting = Event()
    release_connection = Event()
    connection = Mock()
    acquired = []

    def connect():
        connecting.set()
        assert release_connection.wait(2)
        return connection

    def acquire(owner):
        assert owner is connection
        acquired.append(get_ident())

    async def own():
        async with storage.owner_connection() as owner:
            assert owner is connection

    monkeypatch.setattr(storage.engine, "connect", connect)
    monkeypatch.setattr(storage, "acquire_owner", acquire)
    task = asyncio.create_task(own())
    try:
        assert await asyncio.to_thread(connecting.wait, 1)
        # The loop can still handle shutdown and heartbeat callbacks during DB I/O.
        await asyncio.sleep(0)
        assert task.done() is False
    finally:
        release_connection.set()
    await asyncio.wait_for(task, 2)
    assert acquired[0] != get_ident()
    connection.invalidate.assert_called_once()
    connection.close.assert_called_once()
