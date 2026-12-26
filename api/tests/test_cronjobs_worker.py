import asyncio
import signal
from contextlib import asynccontextmanager
from threading import Event, Thread, get_ident
from typing import Any
from unittest.mock import Mock

import pytest
from apscheduler.schedulers.blocking import BlockingScheduler

from cronjobs import main
from cronjobs.cvd import collector, storage
from cronjobs.cvd.contracts import Universe


def test_blocking_scheduler_runs_maintenance_during_collection_and_waits_for_final_flush(
    monkeypatch,
):
    signals: dict[int, Any] = {}
    collecting = Event()
    maintained = Event()
    thread_ids = []
    checkpoints = []
    failures = []
    scheduler = BlockingScheduler()

    def install_handler(sig, handler):
        previous = signals.get(sig, signal.SIG_DFL)
        signals[sig] = handler
        return previous

    def maintenance():
        thread_ids.append(get_ident())
        assert collecting.wait(1)
        maintained.set()

    async def collect(stop):
        thread_ids.append(get_ident())
        collecting.set()
        await stop.wait()
        checkpoints.append("final partial checkpoint")

    def worker():
        try:
            main.main()
        except Exception as error:
            failures.append(error)

    scheduler.add_job(maintenance)
    monkeypatch.setattr(main.signal, "signal", install_handler)
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "create_scheduler", lambda: scheduler)
    monkeypatch.setattr(collector, "run", collect)
    thread = Thread(target=worker)
    thread.start()
    try:
        assert maintained.wait(2)
        signals[signal.SIGTERM](signal.SIGTERM, None)
    finally:
        if scheduler.running:
            signals[signal.SIGTERM](signal.SIGTERM, None)
        thread.join(3)

    assert not thread.is_alive()
    assert failures == []
    assert len(thread_ids) == 2 and thread_ids[0] != thread_ids[1]
    assert checkpoints == ["final partial checkpoint"]
    assert not scheduler.running
    assert signals == {signal.SIGTERM: signal.SIG_DFL, signal.SIGINT: signal.SIG_DFL}


@pytest.mark.asyncio
async def test_collector_failures_retry_with_backoff_without_stopping_cronjobs(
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

    monkeypatch.setattr(collector, "run", collect)
    monkeypatch.setattr(collector.random, "uniform", lambda *_: 0.25)
    monkeypatch.setattr(collector.asyncio, "wait_for", retry_wait)
    await collector.supervise_cvd(stop)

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

    monkeypatch.setattr(collector, "run", collect)
    await asyncio.wait_for(collector.supervise_cvd(stop), 1)
    assert attempts == [1]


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

    monkeypatch.setattr(
        collector,
        "load_contracts",
        lambda: Universe("kucoin_futures", {"SOLUSDTM": 0.1}),
    )
    monkeypatch.setattr(collector, "stream_executions", stream)
    monkeypatch.setattr(collector, "restore", Mock())
    monkeypatch.setattr(collector, "save_cvd_checkpoint", persist)

    await asyncio.wait_for(collector.run(stop), 2)

    assert len(persisted) == 2  # Regular flush, then graceful final checkpoint.
    assert persisted[0][0]["symbol"] == "SOLUSDTM"
    assert persisted[0][0]["covered"] is False  # Never acknowledged.
    assert persisted[1][0]["finalized"] is False


@pytest.mark.asyncio
async def test_checkpoint_interval_counts_write_time_and_catches_up_after_a_slow_write(
    monkeypatch,
):
    stop = asyncio.Event()
    connection = Mock(invalidated=False)
    elapsed = [0.0]
    write_durations = iter([3, 7, 0])
    waits = []

    @asynccontextmanager
    async def owner():
        yield connection

    def persist(*args):
        elapsed[0] += next(write_durations)

    async def wait_for(awaitable, timeout):
        waits.append(timeout)
        awaitable.close()
        if len(waits) == 2:
            stop.set()
        raise TimeoutError

    async def stream(*args):
        await stop.wait()

    monkeypatch.setattr(collector, "owner_connection", owner)
    monkeypatch.setattr(collector, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(
        collector,
        "load_contracts",
        lambda: Universe("kucoin_futures", {"SOLUSDTM": 0.1}),
    )
    monkeypatch.setattr(collector, "restore", Mock())
    monkeypatch.setattr(collector, "save_cvd_checkpoint", persist)
    monkeypatch.setattr(collector, "stream_executions", stream)
    monkeypatch.setattr(collector.asyncio, "wait_for", wait_for)

    await collector.run(stop)

    # Three seconds writing leaves two seconds until the next checkpoint;
    # a write taking seven seconds starts its next checkpoint immediately.
    assert waits == [2, 0]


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
    monkeypatch.setattr(storage, "acquire_cvd_owner", acquire)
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
