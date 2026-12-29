import asyncio
import logging
import signal
import sys
from html import escape
from pathlib import Path
from threading import Event
from time import monotonic, time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from streaming.base import BaseStreaming

HEARTBEAT_PATH = Path("/tmp/binbot_streaming.heartbeat")
SWEEP_INTERVAL_SECONDS = 15
WEIGHT_LOG_INTERVAL_SECONDS = 60
log = logging.getLogger(__name__)


def defer_dependency_import(
    importing_module: str | None,
    _imported_module: str,
    _fromlist: tuple[str, ...] | None,
) -> bool:
    """Defer unused SDK exports while keeping application registration eager."""
    return importing_module is not None and (
        importing_module == "pybinbot"
        or importing_module.startswith("pybinbot.")
        or importing_module == "kucoin_universal_sdk"
        or importing_module.startswith("kucoin_universal_sdk.")
    )


def touch_heartbeat() -> None:
    HEARTBEAT_PATH.parent.mkdir(parents=True, exist_ok=True)
    HEARTBEAT_PATH.write_text(f"{time()}\n", encoding="utf-8")


def report_position_failure(bs: "BaseStreaming", symbol: str, failure: str) -> None:
    """Record a failed position sweep on the bot and alert once on Telegram."""
    bot = bs.get_current_bot(symbol)
    message = f"#{escape(symbol)}\nStreaming failed: {escape(failure)}"
    if bot is not None:
        bs.bot_controller.update_logs(f"Streaming failed: {failure}", bot)
        dashboard = (
            f"{bs.config.frontend_domain.rstrip('/')}/bots/futures/edit/{bot.id}"
        )
        message = (
            f"<strong>{escape(bot.name)}</strong> {message}\n"
            f'<a href="{escape(dashboard, quote=True)}">Dashboard</a>'
        )
    bs.telegram_delivery.send_once(message)


def run_positions(stop: Event) -> None:
    """Keep blocking position work sequential and off the collector event loop."""
    from api.databases.utils import get_db_session
    from api.grid_ladders.lifecycle import GridLadderLifecycle
    from streaming.market_feed import rest_weight_used
    from streaming.position_manager import BaseStreaming, PositionManager

    bs = BaseStreaming()
    # Last failure reported per symbol: a repeating error alerts once, and a
    # symbol that recovers will alert again if it fails again.
    reported_failures: dict[str, str] = {}
    weight_logged_at = monotonic()
    try:
        while not stop.is_set():
            sweep_started_at = monotonic()
            hyperliquid = bs.market_feed.hyperliquid
            if (
                hyperliquid is not None
                and sweep_started_at - weight_logged_at >= WEIGHT_LOG_INTERVAL_SECONDS
            ):
                weight_logged_at = sweep_started_at
                log.info(
                    "Hyperliquid REST weight used in the last minute: %d of %d",
                    rest_weight_used(hyperliquid.rate_limiter),
                    hyperliquid.rate_limiter.max_weight,
                )
            bs.market_feed.start_sweep()
            for symbol in tuple(bs.active_bot_pairs):
                if stop.is_set():
                    return
                # One failing symbol must not stop the sweep for the others.
                try:
                    manager = PositionManager(bs, symbol)
                    manager.process_deal()
                    with get_db_session() as session:
                        GridLadderLifecycle(bs, session).process_symbol(symbol)
                except Exception as error:
                    log.exception("Position processing failed for %s", symbol)
                    failure = f"{type(error).__name__}: {error}"[:300]
                    if reported_failures.get(symbol) != failure:
                        reported_failures[symbol] = failure
                        try:
                            report_position_failure(bs, symbol, failure)
                        except Exception:
                            log.exception("Unable to report failure for %s", symbol)
                else:
                    reported_failures.pop(symbol, None)
                touch_heartbeat()

            if stop.is_set():
                return
            # Before new pairs are read, so no bot is handled by old clients.
            if bs.settings_changed():
                log.warning("Exchange or fiat changed; rebuilding the clients")
                bs.swing_protection_feed.close()
                bs = BaseStreaming()
            else:
                bs.get_all_active_pairs()
            touch_heartbeat()
            stop.wait(
                max(0.0, SWEEP_INTERVAL_SECONDS - (monotonic() - sweep_started_at))
            )

    finally:
        bs.swing_protection_feed.close()


async def run_worker() -> None:
    positions_stop = Event()
    loop = asyncio.get_running_loop()

    def shutdown() -> None:
        positions_stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, shutdown)
    try:
        await asyncio.to_thread(run_positions, positions_stop)
    finally:
        shutdown()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)


def main() -> None:
    # Configure before loading the worker's dependency graph. Keeping this in
    # main avoids changing import behaviour in API/cronjobs or test processes.
    sys.set_lazy_imports_filter(defer_dependency_import)
    sys.set_lazy_imports("all")

    from pybinbot import configure_logging

    configure_logging(force=True)
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
