"""Hyperliquid's public trades WebSocket, as a CVD execution feed.

Sizes are in coins, so every multiplier is 1. Each new subscription first
sends the market's latest trades, which can be older than this collector.
"""

import asyncio
from collections.abc import Callable
import json
import logging
import random
import time
from typing import Any

from pybinbot.streaming.hyperliquid.hyperliquid_async_client import (
    HYPERLIQUID_WS_URL,
)
from websockets.asyncio.client import connect

from cronjobs.cvd.flow import Flow, LATE_SECONDS

log = logging.getLogger(__name__)
ACK_TIMEOUT = 10.0
# Hyperliquid closes a connection after 60 seconds without a message.
PING_INTERVAL = 30.0
RECEIVE_TIMEOUT = 60.0
# Trades can be lost from shortly before the last message that did arrive.
GAP_MARGIN = 5.0
MAX_MESSAGE_SIZE = 1024 * 1024
TAKER_SIDES = {"B": "buy", "A": "sell"}


def handle_trades(
    flow: Flow,
    symbol_ids: dict[str, str],
    message: dict,
    pending: dict[str, tuple[str, float]],
    symbols: list[str],
) -> None:
    """Add one feed message to the flow. `symbol_ids` maps Hyperliquid names
    to binbot ids; `pending` holds the subscriptions awaiting an answer."""
    now = time.time()
    channel = message.get("channel")
    if channel == "error":
        raise ValueError(f"Hyperliquid rejected a message: {message.get('data')}")
    if channel == "subscriptionResponse":
        entry = pending.pop(message["data"]["subscription"]["coin"], None)
        if entry:
            flow.acknowledged[entry[0]] = now
        return
    if channel != "trades":
        return
    for trade in message["data"]:
        symbol = symbol_ids.get(trade.get("coin"))
        if symbol is None or symbol not in symbols:
            flow.rejected += 1
            flow.disconnect(symbols, now)
            raise ValueError("Invalid execution envelope")
        timestamp_ns = int(trade["time"]) * 1_000_000
        # History that a new subscription replays: not an uncertainty.
        if (
            timestamp_ns < flow.started_ns
            or timestamp_ns <= flow.replay_cutoffs.get(symbol, 0)
            or timestamp_ns < int((now - LATE_SECONDS) * 1e9)
        ):
            continue
        flow.accept(
            {
                "symbol": symbol,
                "tradeId": trade.get("tid"),
                "side": TAKER_SIDES.get(trade.get("side")),
                "price": trade.get("px"),
                "size": trade.get("sz"),
                "ts": timestamp_ns,
            },
            now,
        )


async def stream_trades(
    symbols: list[str],
    stop: asyncio.Event,
    on_message: Callable[[dict, dict[str, tuple[str, float]], list[str]], None],
    on_disconnect: Callable[[list[str], float], None],
    *,
    names: dict[str, str],
) -> None:
    """Stream trades of `symbols` (binbot ids), reconnecting until stopped.

    The callbacks are those of the KuCoin feed. `names` gives each symbol's
    Hyperliquid name.
    """
    failures = 0
    # A dead connection is detected late, so a gap starts at the last message.
    last_received = time.time()
    while not stop.is_set():
        healthy_since = time.monotonic()
        try:
            async with connect(
                HYPERLIQUID_WS_URL,
                ping_interval=None,
                max_size=MAX_MESSAGE_SIZE,
                open_timeout=20,
            ) as ws:
                pending: dict[str, tuple[str, float]] = {}

                async def subscribe() -> None:
                    for symbol in symbols:
                        pending[names[symbol]] = (symbol, time.monotonic())
                        await ws.send(
                            json.dumps(
                                {
                                    "method": "subscribe",
                                    "subscription": {
                                        "type": "trades",
                                        "coin": names[symbol],
                                    },
                                }
                            )
                        )
                        # Well inside the limit of 2000 messages a minute.
                        await asyncio.sleep(0.05)

                async def heartbeat() -> None:
                    pinged = time.monotonic()
                    while True:
                        now = time.monotonic()
                        if now - pinged >= PING_INTERVAL:
                            pinged = now
                            await ws.send(json.dumps({"method": "ping"}))
                        if any(
                            now - sent > ACK_TIMEOUT for _, sent in pending.values()
                        ):
                            raise TimeoutError("Subscription acknowledgement timeout")
                        await asyncio.sleep(0.5)

                async def receive() -> None:
                    nonlocal last_received
                    while True:
                        raw: Any = await asyncio.wait_for(ws.recv(), RECEIVE_TIMEOUT)
                        on_message(json.loads(raw), pending, symbols)
                        last_received = time.time()

                async with asyncio.TaskGroup() as group:
                    group.create_task(subscribe())
                    group.create_task(heartbeat())
                    group.create_task(receive())
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.warning(
                "shard disconnected symbols=%s reason=%s",
                len(symbols),
                str(error),
                exc_info=True,
            )
        finally:
            # Never less than 30 seconds back: a message that just arrived does
            # not show that earlier trades did.
            on_disconnect(symbols, min(time.time() - 30, last_received - GAP_MARGIN))
        failures = 0 if time.monotonic() - healthy_since > 60 else min(failures + 1, 6)
        try:
            await asyncio.wait_for(
                stop.wait(), min(60, 2**failures) + random.uniform(0, 1)
            )
        except TimeoutError:
            pass
