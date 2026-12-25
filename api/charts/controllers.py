import logging
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from api.charts.models import MarketBreadthSample
from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.crud.market_breadth_crud import MarketBreadthCrud
from api.databases.crud.top_gainers_losers_series_crud import (
    TopGainersLosersSeriesCrud,
    futures_source,
)
from api.databases.tables.market_breadth_table import MarketBreadthTable
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.tables.symbol_table import SymbolTable
from api.databases.utils import independent_session
from api.exchange_apis.hyperliquid.tickers import (
    HyperliquidTicker,
    hyperliquid_tickers,
)
from api.exchange_apis.kucoin.futures.market_activity import (
    INTERVAL_MS,
    ClosedCandleActivity,
    closed_candle_activity,
)
from kucoin_universal_sdk.generate.futures.market.model_get_all_symbols_data import (
    GetAllSymbolsData,
)
from pybinbot import BinanceApi, ExchangeId, KucoinFutures
from api.tools.config import Config
from api.tools.utils import utc_now


class MarketDominationController:
    """
    Reads/writes market-breadth samples in Postgres.
    """

    def __init__(self, session: Session | None = None) -> None:
        self.config = Config()
        self.session = session if session is not None else independent_session()
        self.autotrade_db = AutotradeCrud(session=self.session)
        self.autotrade_settings = self.autotrade_db.get_settings()
        self.exchange = ExchangeId(self.autotrade_settings.exchange_id)
        self.binance_api = BinanceApi(
            key=self.config.binance_key, secret=self.config.binance_secret
        )
        self.kucoin_futures_api = KucoinFutures(
            key=self.config.kucoin_key,
            secret=self.config.kucoin_secret,
            passphrase=self.config.kucoin_passphrase,
        )

    def _normalize_market_breadth_ticker(
        self, item: Any, fallback_timestamp: datetime | None = None
    ) -> dict[str, Any] | None:
        if self.exchange in (ExchangeId.KUCOIN, ExchangeId.HYPERLIQUID):
            try:
                status = getattr(item.status, "value", item.status)
                is_active_usdt_perpetual = (
                    status == "Open"
                    and item.settle_currency == self.autotrade_settings.fiat
                    and not bool(item.is_inverse)
                    and item.price_chg_pct is not None
                    and float(item.last_trade_price) > 0
                    and float(item.turnover_of24h) > 0
                )
            except AttributeError, TypeError, ValueError:
                return None
            if not is_active_usdt_perpetual:
                return None
            return {
                "symbol": item.symbol,
                "last_price": float(item.last_trade_price),
                "price_change_percent": float(item.price_chg_pct) * 100,
                "volume": float(item.turnover_of24h),
                "close_time": fallback_timestamp,
                "matches_fiat": True,
            }

        return {
            "symbol": item["symbol"],
            "last_price": float(item["lastPrice"]),
            "price_change_percent": float(item["priceChangePercent"]),
            "volume": float(item["volume"]),
            "close_time": datetime.fromtimestamp(
                float(item["closeTime"]) / 1000, tz=timezone.utc
            ),
            "matches_fiat": item["symbol"].endswith(self.autotrade_settings.fiat),
        }

    def _calculate_market_breadth_sample(
        self, market_tickers: Iterable[Any], fallback_timestamp: datetime | None = None
    ) -> MarketBreadthSample:
        advancers = 0
        decliners = 0
        total_volume = 0.0
        gains: list[float] = []
        losses: list[float] = []
        timestamp = fallback_timestamp

        for raw_item in market_tickers:
            item = self._normalize_market_breadth_ticker(raw_item, fallback_timestamp)
            if not item:
                continue

            if item["matches_fiat"] and float(item["last_price"]) > 0:
                price_change_percent = item["price_change_percent"]

                if price_change_percent > 0:
                    advancers += 1
                    gains.append(price_change_percent)
                elif price_change_percent < 0:
                    decliners += 1
                    losses.append(price_change_percent)

                total_volume += item["volume"]
                timestamp = item["close_time"]

        avg_gain = sum(gains) / len(gains) if gains else 0.0
        avg_loss = abs(sum(losses) / len(losses)) if losses else 0.0

        gain_power = advancers * avg_gain
        loss_power = decliners * avg_loss

        if (gain_power + loss_power) > 0:
            strength_index = (gain_power - loss_power) / (gain_power + loss_power)
        else:
            strength_index = 0.0

        if (advancers + decliners) > 0:
            market_breadth = (advancers - decliners) / (advancers + decliners)
        else:
            market_breadth = 0.0

        timestamp = timestamp or utc_now()

        return MarketBreadthSample(
            timestamp=timestamp,
            source=self.exchange.value,
            advancers=advancers,
            decliners=decliners,
            market_breadth=market_breadth,
            avg_gain=avg_gain,
            avg_loss=avg_loss,
            total_volume=total_volume,
            strength_index=strength_index,
        )

    def registered_futures_symbols(self) -> set[str]:
        """Active symbols that binbot trades on KuCoin."""
        return set(
            self.session.exec(
                select(SymbolTable.id)
                .join(
                    SymbolExchangeTable,
                    col(SymbolExchangeTable.symbol_id) == col(SymbolTable.id),
                )
                .where(
                    SymbolExchangeTable.exchange_id == ExchangeId.KUCOIN,
                    col(SymbolTable.active).is_(True),
                )
            ).all()
        )

    def ingest_market_breadth(self) -> dict[str, Any] | None:
        """
        Capture one market-breadth sample. Called just after each 15m boundary
        by the cron. On KuCoin it also stores, for each registered contract,
        the candle that closed at that boundary and the open interest.
        """
        # The cron keeps this instance, so read an exchange change here.
        self.autotrade_settings = self.autotrade_db.get_settings()
        self.exchange = ExchangeId(self.autotrade_settings.exchange_id)
        active_contracts: Sequence[GetAllSymbolsData | HyperliquidTicker] = []
        activity: dict[str, ClosedCandleActivity] = {}
        if self.exchange == ExchangeId.KUCOIN:
            response = self.kucoin_futures_api.futures_market_api.get_all_symbols()
            market_tickers = response.data or []
            fallback_timestamp = utc_now()
            active_contracts = [
                contract
                for contract in market_tickers
                if TopGainersLosersSeriesCrud._has_active_market(
                    contract, self.autotrade_settings.fiat
                )
            ]
            registered = self.registered_futures_symbols()
            boundary_ms = (
                int(fallback_timestamp.timestamp() * 1000) // INTERVAL_MS * INTERVAL_MS
            )
            activity = closed_candle_activity(
                self.kucoin_futures_api,
                sorted(
                    contract.symbol
                    for contract in active_contracts
                    if contract.symbol is not None and contract.symbol in registered
                ),
                boundary_ms,
            )
        elif self.exchange == ExchangeId.HYPERLIQUID:
            market_tickers = active_contracts = hyperliquid_tickers(self.session)
            fallback_timestamp = utc_now()
        else:
            ticker_data = self.binance_api.ticker_24()
            market_tickers = ticker_data or []
            fallback_timestamp = None

        market_breadth_sample = self._calculate_market_breadth_sample(
            market_tickers, fallback_timestamp
        )
        payload = market_breadth_sample.model_dump()

        row = MarketBreadthTable(
            timestamp=market_breadth_sample.timestamp,
            source=market_breadth_sample.source,
            advancers=market_breadth_sample.advancers,
            decliners=market_breadth_sample.decliners,
            adp=market_breadth_sample.market_breadth,
            avg_gain=market_breadth_sample.avg_gain,
            avg_loss=market_breadth_sample.avg_loss,
            total_volume=market_breadth_sample.total_volume,
            strength_index=market_breadth_sample.strength_index,
        )
        self.session.add(row)
        try:
            if self.exchange in (ExchangeId.KUCOIN, ExchangeId.HYPERLIQUID):
                TopGainersLosersSeriesCrud.record_futures_prices(
                    self.session,
                    active_contracts,
                    market_breadth_sample.timestamp,
                    futures_source(self.exchange),
                    activity,
                )
            self.session.commit()
        except IntegrityError as exc:
            # (timestamp, source) already exists — duplicate cron tick.
            self.session.rollback()
            logging.warning(
                "market_breadth integrity error for ts=%s src=%s: %s",
                market_breadth_sample.timestamp,
                market_breadth_sample.source,
                exc,
            )
            return None
        return payload

    def get_market_breadth_series(
        self, size: int = 7, window: int = 8, exchange: ExchangeId | None = None
    ) -> dict[str, list] | None:
        """
        Return newest-first 24h breadth for the selected exchange.
        The EMA is computed from stored samples for strategy consumers.
        """
        selected_exchange = exchange or self.exchange
        series = MarketBreadthCrud(session=self.session).query_series(
            size=size, window=window, exchange=selected_exchange
        )
        if series is None:
            return None
        return series.model_dump()
