import signal
from types import FrameType

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.blocking import BlockingScheduler
from api.account.controller import ConsolidatedAccounts
from api.databases.crud.signals_crud import SignalsCrud
from api.databases.crud.top_gainers_losers_series_crud import (
    TopGainersLosersSeriesCrud,
)
from api.databases.symbols_etl import SymbolDataEtl
from api.charts.controllers import MarketDominationController
from api.databases.utils import independent_session
from api.exchange_apis.hyperliquid.account import alert_api_wallet_expiry
from pybinbot import configure_logging
from api.tools.config import Config
from cronjobs.cvd.collector import CvdCollector


def create_scheduler() -> BlockingScheduler:
    config = Config()
    scheduler = BlockingScheduler()
    consolidated_accounts = ConsolidatedAccounts(session=independent_session())
    market_domination = MarketDominationController()
    symbols_crud = SymbolDataEtl()
    signals_crud = SignalsCrud()
    top_gainers_losers_series_crud = TopGainersLosersSeriesCrud(
        session=independent_session()
    )

    # Jobs should be distributed as far as possible from each other
    # to avoid overloading RAM and also avoid hitting rate limits due to high weight
    # that's why they are placed in off-peak windows.
    scheduler.add_job(
        func=symbols_crud.etl_symbols_ingestion,
        trigger="cron",
        timezone=config.timezone,
        day_of_week="wed,sat",
        hour=4,
        minute=0,
        id="update_symbols",
    )
    scheduler.add_job(
        func=consolidated_accounts.store_balance,
        trigger="cron",
        timezone=config.timezone,
        hour=1,
        minute=1,
        id="store_balance",
    )
    # Hyperliquid API wallets expire; warn on Telegram before they do.
    scheduler.add_job(
        func=alert_api_wallet_expiry,
        trigger="cron",
        timezone=config.timezone,
        hour=9,
        minute=0,
        id="alert_hyperliquid_api_wallet_expiry",
    )
    scheduler.add_job(
        func=signals_crud.delete_entries_older_than_14_days,
        trigger="cron",
        timezone=config.timezone,
        day_of_week=6,
        hour=1,
        minute=5,
        id="delete_old_signals",
    )
    scheduler.add_job(
        func=top_gainers_losers_series_crud.delete_entries_older_than_one_year,
        trigger="cron",
        timezone=config.timezone,
        day_of_week=6,
        hour=1,
        minute=10,
        id="delete_old_top_gainers_losers_series",
    )
    # One minute after each 15m boundary, so the candle that closed at the
    # boundary and the open interest at the boundary are both published.
    scheduler.add_job(
        func=market_domination.ingest_market_breadth,
        trigger="cron",
        timezone="UTC",
        minute="1,16,31,46",
        second=0,
        coalesce=True,
        misfire_grace_time=60,
        id="ingest_market_breadth",
    )
    scheduler.add_job(
        func=top_gainers_losers_series_crud.ingest,
        trigger="cron",
        timezone="UTC",
        minute="0,30",
        second=0,
        coalesce=True,
        misfire_grace_time=60,
        id="ingest_top_gainers_losers",
    )
    return scheduler


def main() -> None:
    configure_logging(force=True)
    collector = CvdCollector()
    scheduler = create_scheduler()
    scheduler.add_executor(ThreadPoolExecutor(max_workers=1), alias="cvd")
    scheduler.add_job(
        collector.run,
        trigger="date",
        id="collect_cvd",
        executor="cvd",
        max_instances=1,
        misfire_grace_time=None,
    )

    def shutdown(_signum: int, _frame: FrameType | None) -> None:
        collector.stop()
        if scheduler.running:
            scheduler.shutdown(wait=True)

    previous_handlers = {
        sig: signal.signal(sig, shutdown) for sig in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        scheduler.start()
    finally:
        shutdown(0, None)
        for sig, previous in previous_handlers.items():
            signal.signal(sig, previous)


if __name__ == "__main__":
    main()
