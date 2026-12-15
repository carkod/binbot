"""Host CVD shards, refresh contracts and checkpoint within cronjobs.main."""

import asyncio
from functools import partial
import logging
import random
import time
from threading import Lock
from time import monotonic

from api.databases.crud.cvd_crud import save_cvd_checkpoint
from cronjobs.cvd.contracts import load_contracts
from cronjobs.cvd.flow import Flow, handle_message
from cronjobs.cvd.storage import owner_connection, restore
from cronjobs.cvd.kucoin_futures import stream_executions

log = logging.getLogger("cvd")
SHARD_SIZE = 100  # Operational choice; Classic Futures currently has no topic cap.
CHECKPOINT_INTERVAL_SECONDS = 5


class CvdCollector:
    """A blocking scheduler job owning the collector's WebSocket event loop."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._shutdown_requested = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None

    def run(self) -> None:
        with asyncio.Runner() as runner:
            stop = asyncio.Event()
            with self._lock:
                if self._shutdown_requested:
                    return
                self._loop = runner.get_loop()
                self._stop = stop
            try:
                runner.run(supervise_cvd(stop))
            finally:
                with self._lock:
                    self._loop = None
                    self._stop = None

    def stop(self) -> None:
        """Wake collection from the scheduler thread and allow its final flush."""
        with self._lock:
            self._shutdown_requested = True
            if self._loop is not None and self._stop is not None:
                self._loop.call_soon_threadsafe(self._stop.set)


async def supervise_cvd(stop: asyncio.Event) -> None:
    """Restart collection failures while the other cronjobs continue."""
    failures = 0
    while not stop.is_set():
        started = monotonic()
        try:
            await run(stop)
            if stop.is_set():
                return
            raise RuntimeError("CVD collection exited unexpectedly")
        except Exception:
            failures = 1 if monotonic() - started >= 60 else min(failures + 1, 6)
            delay = min(60, 2**failures) + random.uniform(0, 1)
            log.exception("CVD collection failed; restarting in %.1fs", delay)
            try:
                await asyncio.wait_for(stop.wait(), delay)
            except TimeoutError:
                pass


async def run(stop: asyncio.Event) -> None:
    # Never allow SQLAlchemy to reconnect this owner connection after failure.
    async with owner_connection() as connection:
        flow = Flow(await asyncio.to_thread(load_contracts), time.time_ns())
        await asyncio.to_thread(restore, connection, flow)
        tasks: list[asyncio.Task] = []
        next_refresh = time.time() + 900
        pending_contracts = None
        graceful = False
        try:
            while not stop.is_set():
                checkpoint_started = monotonic()
                now = time.time()
                flow.tick(now)
                if now >= next_refresh:
                    try:
                        pending_contracts = await asyncio.to_thread(load_contracts)
                        next_refresh = now + 900
                    except Exception:
                        log.exception("contract refresh failed")
                        next_refresh = now + 60
                if (
                    pending_contracts is not None
                    and pending_contracts != flow.contracts
                    and int(now) % 60 < 10
                ):
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    tasks = []
                    flow.disconnect(list(flow.contracts), now)
                    flow.contracts = pending_contracts
                    # Membership changes take effect at the NEXT UTC minute.
                    next_minute = int(now) // 60 * 60 + 60
                    log.info(
                        "universe refreshed effective_minute=%s symbols=%s",
                        next_minute,
                        len(flow.contracts),
                    )
                if not tasks and flow.contracts:
                    symbols = sorted(flow.contracts)
                    tasks = [
                        asyncio.create_task(
                            stream_executions(
                                symbols[i : i + SHARD_SIZE],
                                stop,
                                partial(handle_message, flow),
                                flow.disconnect,
                            )
                        )
                        for i in range(0, len(symbols), SHARD_SIZE)
                    ]
                    log.info(
                        "connections=%s subscriptions=%s", len(tasks), len(symbols)
                    )
                for task in tasks:
                    if task.done():
                        task.result()
                        raise RuntimeError("CVD shard exited unexpectedly")
                snapshot = flow.snapshot(now)
                try:
                    await asyncio.to_thread(
                        save_cvd_checkpoint, connection, snapshot, now
                    )
                except Exception:
                    log.exception(
                        "flush failed; stopping owner, restart will retain saved totals and mark uncertainty"
                    )
                    raise
                flow.prune(now)
                latest = max((row["minute"] for row in snapshot), default=None)
                log.info(
                    "checkpoint=%s expected=%s acknowledged=%s covered=%s last_trade_ns=%s trades=%s dedup_entries=%s rejected=%s",
                    int(now),
                    len(flow.contracts),
                    len(flow.acknowledged),
                    sum(row["covered"] for row in snapshot if row["minute"] == latest),
                    flow.last_trade_ns,
                    flow.trades,
                    flow.seen_count,
                    flow.rejected,
                )
                try:
                    await asyncio.wait_for(
                        stop.wait(),
                        max(
                            0,
                            CHECKPOINT_INTERVAL_SECONDS
                            - (monotonic() - checkpoint_started),
                        ),
                    )
                except TimeoutError:
                    pass
            graceful = True
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # Graceful shutdown preserves arrivals since last checkpoint, and marks
            # the unfinished connection interval partial just like an abrupt stop.
            flow.disconnect(list(flow.contracts), time.time() - 30)
            if graceful and not connection.invalidated:
                await asyncio.to_thread(
                    save_cvd_checkpoint,
                    connection,
                    flow.snapshot(time.time()),
                    time.time(),
                )
