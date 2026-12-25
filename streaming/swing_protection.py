"""Nonblocking candle refinement for live structural protection."""

from concurrent.futures import Future, ThreadPoolExecutor

from pybinbot import FuturesExchange, Position
from pybinbot.strategy.swing_protection import (
    PROTECTION_LOOKBACK_MS,
    SwingProtection,
    refine_swing_protection,
)


class SwingProtectionFeed:
    """Poll bounded background reads while normal lifecycle exits continue.

    Cache each symbol/timeframe until its next candle boundary. Permit at
    most two outstanding exchange requests, including queued work. Failure
    or missing history leaves protection with the caller's existing orders.
    """

    def __init__(self, api: FuturesExchange) -> None:
        self.api = api
        self.executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="protection-candles"
        )
        self.requests: dict[tuple[str, int, int], Future[list]] = {}

    def resolve(
        self,
        *,
        candles: list,
        symbol: str,
        position: Position,
        reference_price: float,
        now_ms: int,
        price_precision: int,
        not_before_ms: int,
        max_distance_pct: float,
    ) -> SwingProtection | None:
        history = {15: candles}
        while True:
            selection = refine_swing_protection(
                history,
                position=position,
                reference_price=reference_price,
                now_ms=now_ms,
                price_precision=price_precision,
                buffer_pct=0.1,
                min_distance_pct=0.5,
                max_distance_pct=max_distance_pct,
                not_before_ms=not_before_ms,
            )
            interval = selection.required_interval_minutes
            if interval is None:
                return selection.protection
            interval_ms = interval * 60000
            key = (symbol, interval, now_ms // interval_ms)
            for stale, future in list(self.requests.items()):
                if stale[2] != now_ms // (stale[1] * 60000) and future.done():
                    del self.requests[stale]
            if key not in self.requests:
                if sum(not future.done() for future in self.requests.values()) >= 2:
                    return None
                self.requests[key] = self.executor.submit(
                    self.api.get_ui_klines,
                    symbol=symbol,
                    interval=f"{interval}min",
                    limit=PROTECTION_LOOKBACK_MS // interval_ms + 1,
                    start_time=now_ms - PROTECTION_LOOKBACK_MS,
                    end_time=now_ms,
                )
            request = self.requests[key]
            if not request.done():
                return None
            try:
                history[interval] = request.result()
            except Exception:
                # An unavailable finer feed falls back through the shared
                # decision. A pending request keeps existing protection.
                history[interval] = []

    def close(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=True)
