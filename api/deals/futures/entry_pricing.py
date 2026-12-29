from time import sleep, time

from typing import NoReturn

from pybinbot import (
    BinanceKlineIntervals,
    BinbotErrors,
    BotModel,
    Candles,
    ContractSpec,
    ExchangeId,
    FuturesExchange,
    Position,
    Status,
    ceil_price_to_tick,
    floor_price_to_tick,
)

from api.databases.crud.bot_crud import BotTableCrud
from api.databases.crud.paper_bot_crud import PaperBotCrud
from api.deals.futures.liquidity import load_futures_order_book
from api.tools.constants import (
    TOP_GAINER_EARLY_MOMENTUM_ALGO,
    TOP_GAINER_FAILURE_REVERSAL_ALGO,
)
from api.deals.futures.utils import (
    ENTRY_ATR_WINDOW,
    closed_candle_atr,
    normalize_entry_klines,
    planned_invalidation_price,
    position_direction,
)


class EntryLiquidityError(BinbotErrors):
    """A persisted rejection or retry deferral from the pre-entry liquidity gate."""


class EntryPricing:
    """
    Entry limit pricing and pre-entry gates for one entry attempt of a
    futures bot: candle-anchored limits, top-gainer retest validation,
    displacement bands and order-book liquidity checks.

    Create one per attempt. body_capped_entry_limit_price() records the
    candle reference that prepare_entry_limit_price() then checks against.
    """

    ENTRY_TREND_WINDOW = 50
    ENTRY_ATR_MULTIPLIER = 0.5
    ENTRY_MIN_ALLOWANCE_PCT = 0.5
    ENTRY_MAX_ALLOWANCE_PCT = 1.5
    ENTRY_FALLBACK_ALLOWANCE_PCT = 0.75
    # Top-gainer retests adapt to both realized volatility and the live book.
    # A quarter ATR centers the old 0.5% heuristic at 2% ATR; two spreads and
    # two ticks keep the distance meaningful for each contract. The 1% cap is
    # half of this strategy's current 2% stop and prevents unfillable deep bids.
    TOP_GAINER_RETEST_ATR_MULTIPLIER = 0.25
    TOP_GAINER_RETEST_FALLBACK_DISCOUNT_PCT = 0.5
    TOP_GAINER_RETEST_MIN_DISCOUNT_PCT = 0.1
    TOP_GAINER_RETEST_MAX_DISCOUNT_PCT = 1.0
    TOP_GAINER_RETEST_SPREAD_MULTIPLIER = 2.0
    TOP_GAINER_RETEST_MIN_TICKS = 2
    ENTRY_BOOK_MAX_ATTEMPTS = 3
    ENTRY_BOOK_RETRY_SECONDS = 1.0
    # Thin books can go many seconds between quote updates without being
    # genuinely stale (KuCoin's ts reflects the last book change, not "now"),
    # confirmed against live low-cap futures books (~15s observed on a quiet
    # book). 20s comfortably clears that while still catching a hung fetch.
    ENTRY_BOOK_MAX_DATA_AGE_MS = 20_000
    ENTRY_DISPLACEMENT_RETRY_MARKER = "Entry displacement retry 1/1:"

    def __init__(
        self,
        bot: BotModel,
        futures_api: FuturesExchange,
        exchange_symbol: str,
        contract_spec: ContractSpec,
        tick_size: float,
        controller: BotTableCrud | PaperBotCrud,
    ) -> None:
        self.active_bot = bot
        self.futures_api = futures_api
        self.exchange_symbol = exchange_symbol
        self.contract_spec = contract_spec
        self.tick_size = tick_size
        self.controller = controller
        # Set by body_capped_entry_limit_price(); reused by
        # prepare_entry_limit_price() keeps the submitted limit inside the
        # same candle-reference band without a second klines fetch.
        self._entry_reference_price: float | None = None
        self._entry_allowance_pct: float | None = None
        self._top_gainer_volatility_discount_pct: float | None = None

    @property
    def exchange_name(self) -> str:
        return ExchangeId(self.active_bot.exchange_id).display_name

    def body_capped_entry_limit_price(self) -> float:
        interval = BinanceKlineIntervals(
            self.active_bot.candlestick_interval
        ).to_kucoin_interval()
        try:
            klines = self.futures_api.get_ui_klines(
                symbol=self.exchange_symbol,
                interval=interval,
                limit=max(ENTRY_ATR_WINDOW + 3, self.ENTRY_TREND_WINDOW + 1),
            )
        except Exception as exc:
            self.active_bot.add_log(
                f"Entry rejected: unable to load reliable candle data ({exc})."
            )
            raise BinbotErrors(
                "Reliable current and completed candles are unavailable for futures entry."
            ) from exc

        klines = normalize_entry_klines(klines)
        completed_candles, current_candle = Candles.partition_closed_candles(
            klines,
            now_ms=int(time() * 1000),
        )
        if not completed_candles or current_candle is None:
            raise BinbotErrors(
                "Reliable current and completed candles are unavailable for futures entry."
            )

        previous_close = float(completed_candles[-1][4])
        current_open = float(current_candle[1])
        current_close = float(current_candle[4])
        if previous_close <= 0 or current_open <= 0 or current_close <= 0:
            self.active_bot.add_log(
                "Entry rejected: candle open, current close, or previous close is invalid."
            )
            raise BinbotErrors(
                "Reliable candle open, current close, and previous close are unavailable "
                "for futures entry."
            )

        if self.active_bot.name == TOP_GAINER_EARLY_MOMENTUM_ALGO:
            self._entry_reference_price = previous_close
            atr = closed_candle_atr(completed_candles)
            if atr is None:
                volatility_discount_pct = self.TOP_GAINER_RETEST_FALLBACK_DISCOUNT_PCT
                discount_source = "fallback"
            else:
                volatility_discount_pct = (
                    self.TOP_GAINER_RETEST_ATR_MULTIPLIER * atr / previous_close * 100
                )
                discount_source = "ATR"

            volatility_discount_pct = max(
                self.TOP_GAINER_RETEST_MIN_DISCOUNT_PCT,
                min(
                    volatility_discount_pct,
                    self.TOP_GAINER_RETEST_MAX_DISCOUNT_PCT,
                ),
            )
            self._top_gainer_volatility_discount_pct = volatility_discount_pct
            self._entry_allowance_pct = volatility_discount_pct
            try:
                raw_tick_size = self.contract_spec.tick_size
                if raw_tick_size is None:
                    raise ValueError("tick size is missing")
                tick_size = float(raw_tick_size)
                entry_limit_price = floor_price_to_tick(
                    previous_close * (1 - volatility_discount_pct / 100),
                    tick_size,
                )
            except (TypeError, ValueError) as exc:
                self.active_bot.add_log(
                    f"Entry rejected: invalid {self.exchange_name} futures tick size ({exc})."
                )
                raise BinbotErrors(
                    "Reliable tick-size data is unavailable for futures entry."
                ) from exc

            actual_discount_pct = (
                (previous_close - entry_limit_price) / previous_close * 100
            )
            self._entry_allowance_pct = actual_discount_pct
            self.active_bot.add_log(
                "Top-gainer momentum retest entry (provisional): "
                f"confirmation_close={previous_close}, "
                f"volatility_discount={volatility_discount_pct:.2f}% "
                f"({discount_source}), tick_size={tick_size}, "
                f"limit={entry_limit_price}."
            )
            return entry_limit_price

        is_failure_reversal = self.active_bot.name == TOP_GAINER_FAILURE_REVERSAL_ALGO
        planned_entry_price = self.active_bot.entry_price
        if is_failure_reversal:
            anchor_price = current_close
        elif planned_entry_price:
            # The planner (e.g. binquant's agent) decided this price from an
            # older snapshot; the fresh book below re-validates it.
            anchor_price = planned_entry_price
        elif self.active_bot.position == Position.short:
            anchor_price = min(current_open, previous_close)
        else:
            anchor_price = max(current_open, previous_close)

        self._entry_reference_price = anchor_price
        atr = closed_candle_atr(completed_candles)
        if atr is None:
            allowance_pct = self.ENTRY_FALLBACK_ALLOWANCE_PCT
            allowance_source = "fallback"
        else:
            atr_allowance_pct = self.ENTRY_ATR_MULTIPLIER * atr / anchor_price * 100
            allowance_pct = max(
                self.ENTRY_MIN_ALLOWANCE_PCT,
                min(atr_allowance_pct, self.ENTRY_MAX_ALLOWANCE_PCT),
            )
            allowance_source = "ATR"

        self._entry_allowance_pct = allowance_pct
        if is_failure_reversal:
            entry_limit_price = floor_price_to_tick(anchor_price, self.tick_size)
        else:
            direction = position_direction(self.active_bot.position)
            entry_limit_price = floor_price_to_tick(
                anchor_price * (1 + direction * allowance_pct / 100),
                self.tick_size,
            )
        if is_failure_reversal:
            entry_label = "Top-gainer failure-reversal prompt entry"
        elif planned_entry_price:
            entry_label = "Planned-price entry"
        elif self.active_bot.recovery_params is not None:
            entry_label = "Recovery body-capped entry"
        else:
            entry_label = "Body-capped entry"
        self.active_bot.add_log(
            f"{entry_label}: "
            f"anchor={anchor_price}, allowance={allowance_pct:.2f}% "
            f"({allowance_source}), limit={entry_limit_price}."
        )
        return entry_limit_price

    def prepare_entry_limit_price(self, candidate_limit_price: float) -> float:
        """Prepare a bounded limit price; the entry lifecycle owns fill decisions."""
        for attempt in range(self.ENTRY_BOOK_MAX_ATTEMPTS):
            try:
                order_book = load_futures_order_book(
                    self.futures_api, self.exchange_symbol
                )
                if order_book.data_age_ms > self.ENTRY_BOOK_MAX_DATA_AGE_MS:
                    raise ValueError(
                        f"order book is stale ({order_book.data_age_ms}ms)"
                    )
                break
            except Exception as error:
                if attempt + 1 == self.ENTRY_BOOK_MAX_ATTEMPTS:
                    self.reject_entry_for_liquidity(
                        f"Entry rejected: unable to load a reliable {self.exchange_name} futures order book after {self.ENTRY_BOOK_MAX_ATTEMPTS} attempts ({error}).",
                        cause=error,
                    )
                self.active_bot.add_log(
                    f"Entry order-book retry {attempt + 1}/{self.ENTRY_BOOK_MAX_ATTEMPTS - 1}: {error}"
                )
                sleep(self.ENTRY_BOOK_RETRY_SECONDS)

        best_bid = order_book.bids[0].price
        best_ask = order_book.asks[0].price
        midpoint = (best_bid + best_ask) / 2
        spread_bps = (best_ask - best_bid) / midpoint * 10000
        if self.active_bot.name == TOP_GAINER_EARLY_MOMENTUM_ALGO:
            volatility_discount_pct = self._top_gainer_volatility_discount_pct
            if volatility_discount_pct is None or self._entry_reference_price is None:
                self.reject_entry_for_liquidity(
                    "Entry rejected: top-gainer volatility discount is unavailable."
                )

            try:
                raw_tick_size = self.contract_spec.tick_size
                if raw_tick_size is None:
                    raise ValueError("tick size is missing")
                tick_size = float(raw_tick_size)
                tick_distance_pct = (
                    tick_size
                    * self.TOP_GAINER_RETEST_MIN_TICKS
                    / self._entry_reference_price
                    * 100
                )
                spread_distance_pct = (
                    spread_bps * self.TOP_GAINER_RETEST_SPREAD_MULTIPLIER / 100
                )
                discount_pct = min(
                    max(
                        volatility_discount_pct,
                        tick_distance_pct,
                        spread_distance_pct,
                        self.TOP_GAINER_RETEST_MIN_DISCOUNT_PCT,
                    ),
                    self.TOP_GAINER_RETEST_MAX_DISCOUNT_PCT,
                )
                maximum_discount_price = self._entry_reference_price * (
                    1 - self.TOP_GAINER_RETEST_MAX_DISCOUNT_PCT / 100
                )
                candidate_limit_price = floor_price_to_tick(
                    self._entry_reference_price * (1 - discount_pct / 100),
                    tick_size,
                )
                if candidate_limit_price < maximum_discount_price:
                    candidate_limit_price = ceil_price_to_tick(
                        maximum_discount_price,
                        tick_size,
                    )
            except (TypeError, ValueError) as exc:
                self.reject_entry_for_liquidity(
                    f"Entry rejected: invalid top-gainer microstructure data ({exc}).",
                    cause=exc,
                )

            actual_discount_pct = (
                (self._entry_reference_price - candidate_limit_price)
                / self._entry_reference_price
                * 100
            )
            minimum_tick_retest_price = (
                self._entry_reference_price
                - tick_size * self.TOP_GAINER_RETEST_MIN_TICKS
            )
            if candidate_limit_price > minimum_tick_retest_price + tick_size * 1e-9:
                self.reject_entry_for_liquidity(
                    "Entry rejected: exact tick-size quantization cannot place the "
                    f"top-gainer retest at least {self.TOP_GAINER_RETEST_MIN_TICKS} "
                    "ticks below its reference without exceeding the "
                    f"{self.TOP_GAINER_RETEST_MAX_DISCOUNT_PCT:.2f}% cap."
                )
            if actual_discount_pct > self.TOP_GAINER_RETEST_MAX_DISCOUNT_PCT + 1e-9:
                self.reject_entry_for_liquidity(
                    "Entry rejected: exact tick-size quantization would move the "
                    f"top-gainer retest {actual_discount_pct:.2f}% below its "
                    f"reference, beyond the {self.TOP_GAINER_RETEST_MAX_DISCOUNT_PCT:.2f}% cap."
                )

            self._entry_allowance_pct = actual_discount_pct
            self.active_bot.add_log(
                "Top-gainer momentum microstructure-aware retest entry: "
                f"confirmation_close={self._entry_reference_price}, "
                f"ATR_component={volatility_discount_pct:.2f}%, "
                f"spread_component={spread_distance_pct:.2f}%, "
                f"tick_component={tick_distance_pct:.2f}%, "
                f"discount={actual_discount_pct:.2f}%, tick_size={tick_size}, "
                f"limit={candidate_limit_price}."
            )

        if self._entry_reference_price is None or self._entry_allowance_pct is None:
            self.reject_entry_for_liquidity(
                "Entry rejected: candle-reference displacement band is unavailable."
            )
        lower_reference_bound = floor_price_to_tick(
            self._entry_reference_price * (1 - self._entry_allowance_pct / 100),
            self.tick_size,
        )
        upper_reference_bound = ceil_price_to_tick(
            self._entry_reference_price * (1 + self._entry_allowance_pct / 100),
            self.tick_size,
        )

        invalidation_price = planned_invalidation_price(self.active_bot)
        if invalidation_price is not None:
            # The side a stop closes against: a long exits at the bid.
            exit_side, exit_price = (
                ("ask", best_ask)
                if self.active_bot.position == Position.short
                else ("bid", best_bid)
            )
            if (exit_price - invalidation_price) * position_direction(
                self.active_bot.position
            ) <= 0:
                self.reject_entry_for_liquidity(
                    f"Entry rejected: fresh {exit_side} {exit_price:.8g} has already "
                    f"crossed the planned invalidation {invalidation_price:.8g}."
                )

        if self.active_bot.name == TOP_GAINER_FAILURE_REVERSAL_ALGO:
            if self.active_bot.position != Position.short:
                self.reject_entry_for_liquidity(
                    "Entry rejected: top-gainer failure reversal must open short."
                )
            candidate_limit_price = min(
                upper_reference_bound, max(lower_reference_bound, best_bid)
            )

        try:
            tick_size = float(self.contract_spec.tick_size)
            candidate_limit_price = (
                ceil_price_to_tick(candidate_limit_price, tick_size)
                if self.active_bot.position == Position.short
                else floor_price_to_tick(candidate_limit_price, tick_size)
            )
        except (TypeError, ValueError) as error:
            self.reject_entry_for_liquidity(
                f"Entry rejected: invalid futures limit price or tick size ({error}).",
                cause=error,
            )

        if not lower_reference_bound <= candidate_limit_price <= upper_reference_bound:
            self.reject_entry_for_displacement(
                f"Entry rejected: {self.exchange_name} futures limit price {candidate_limit_price:.8g} is outside the candle-reference band {lower_reference_bound:.8g}-{upper_reference_bound:.8g}."
            )
        self.active_bot.add_log(
            f"Futures entry limit prepared at {candidate_limit_price:.8g}; best bid/ask={best_bid:.8g}/{best_ask:.8g}. Fill confirmation is deferred to lifecycle order updates."
        )
        return candidate_limit_price

    def reject_entry_for_liquidity(
        self,
        message: str,
        *,
        cause: Exception | None = None,
    ) -> NoReturn:
        self.active_bot.status = Status.error
        self.active_bot.add_log(message)
        self.controller.save(self.active_bot)
        if cause is not None:
            raise EntryLiquidityError(message) from cause
        raise EntryLiquidityError(message)

    def reject_entry_for_displacement(self, message: str) -> NoReturn:
        already_retried = any(
            self.ENTRY_DISPLACEMENT_RETRY_MARKER in str(log)
            for log in self.active_bot.logs
        )
        if already_retried:
            self.reject_entry_for_liquidity(message)

        detail = message.removeprefix("Entry rejected: ")
        self.active_bot.status = Status.pending
        self.active_bot.add_log(
            f"{self.ENTRY_DISPLACEMENT_RETRY_MARKER} {detail} "
            "Bot remains pending and will retry on the next tick."
        )
        self.controller.save(self.active_bot)
        raise EntryLiquidityError(message)
