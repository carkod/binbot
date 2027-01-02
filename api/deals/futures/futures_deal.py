from decimal import ROUND_DOWN, Decimal
from uuid import uuid4

from pybinbot import (
    protective_stop_price,
    ExchangeId,
    BinbotErrors,
    BotModel,
    DealType,
    EntryMode,
    OrderBase,
    OrderRejected,
    OrderModel,
    OrderSide,
    OrderStatus,
    Position,
    Status,
    TimeInForce,
    floor_price_to_tick,
    round_numbers,
)

from api.databases.crud.bot_crud import (
    ACTIVE_BOT_STATUSES,
    BotTableCrud,
    require_live_bot_slot,
)
from api.deals.conditional_entry import ConditionalEntry
from api.deals.futures.entry_pricing import EntryPricing
from api.deals.futures.order_execution import OrderExecution
from api.deals.futures.protective_orders import finished_status
from api.deals.futures.utils import (
    planned_invalidation_price,
    position_direction,
    stop_loss_base_price,
    trailing_armed,
)
from api.tools.constants import (
    TOP_GAINER_EARLY_MOMENTUM_ALGO,
    TOP_GAINER_EARLY_MOMENTUM_PENDING_ENTRY_CANDLES,
    TOP_GAINER_FAILURE_REVERSAL_ALGO,
    TOP_GAINER_FAILURE_REVERSAL_PENDING_ENTRY_TTL_MS,
)
from api.tools.price_grid import take_profit_price, to_decimal
from api.tools.utils import submission_guard


class FuturesPositionDeal(OrderExecution):
    """
    Futures-only deal entry implementation (USDT-M).

    - Position-based (not balance-based)
    - Uses contracts, not qty
    - Orders create / modify positions
    - SL / TP are reduce-only orders
    """

    def _is_recovery_bot(self) -> bool:
        recovery_params = self.active_bot.recovery_params
        return (
            recovery_params is not None and recovery_params.reversal_path == "recovery"
        )

    def calculate_contracts(self, balance: float, price: float) -> float:
        """
        Size futures positions from initial margin (margin-spend interpretation).

        ``fiat_order_size`` is the initial margin the bot commits, not the
        risk-at-stop. ``notional = balance * active_bot.futures_leverage`` and
        ``contracts = notional / (price * multiplier)``. Leverage is saved on
        each bot and bounded to 1x–5x.
        """
        if balance <= 0 or price <= 0:
            return 0

        return self.to_lot_grid(
            Decimal(str(balance))
            * self.active_bot.futures_leverage
            / (Decimal(str(price)) * Decimal(str(self.contract_spec.multiplier)))
        )

    def contracts_to_fiat_order_size(self, contracts: float, price: float) -> float:
        """Convert contracts back to their initial-margin equivalent."""
        if contracts <= 0 or price <= 0:
            return 0.0

        multiplier = self.contract_spec.multiplier

        return round_numbers(
            contracts * price * multiplier / self.active_bot.futures_leverage,
            8,
        )

    def compute_available_balance(self) -> float:
        """
        Compute the available balance for placing a futures BUY order.

        Balance lookup order:
        1. Futures account (available balance)
        2. Main account (spot main wallet)
        3. Trade account (spot trading wallet)

        Returns zero when no account has an available fiat balance.
        """
        futures_available = self.futures_api.get_balance(self.fiat).available
        available_balance = 0.0

        if futures_available > 0:
            available_balance = futures_available
        elif self.futures_api.exchange_id == ExchangeId.KUCOIN:
            # KuCoin keeps idle funds in its spot main and trade accounts.
            # 2) Fall back to MAIN, then TRADE accounts from spot API snapshot
            result_balances, _, _ = self.compute_balance()

            if (
                "main" in result_balances
                and self.fiat in result_balances["main"]
                and float(result_balances["main"][self.fiat]) > 0
            ):
                available_balance = float(result_balances["main"][self.fiat])
            elif (
                "trade" in result_balances
                and self.fiat in result_balances["trade"]
                and float(result_balances["trade"][self.fiat]) > 0
            ):
                available_balance = float(result_balances["trade"][self.fiat])

        return available_balance

    def notional_for_contracts(self, contracts: float, price: float) -> float:
        return contracts * price * self.contract_spec.multiplier

    def required_margin_for_contracts(self, contracts: float, price: float) -> float:
        """
        Estimate the margin needed for a futures order before submitting it.

        Under margin-spend sizing the required margin for a freshly calculated
        position should equal ``fiat_order_size`` (modulo rounding from
        integer contracts), but we recompute it from the contracts actually
        placed so the affordability check uses the exchange-truth notional.
        """
        if contracts <= 0 or price <= 0:
            return 0.0

        notional = self.notional_for_contracts(contracts, price)
        initial_margin = notional / self.active_bot.futures_leverage
        fees = 2 * notional * (self.contract_spec.taker_fee_rate or 0)
        return round_numbers(initial_margin + fees, 8)

    def max_contracts_for_margin(self, available_balance: float, price: float) -> float:
        if available_balance <= 0 or price <= 0:
            return 0

        min_contract_step = self.contract_spec.lot_size
        per_contract_margin = self.required_margin_for_contracts(
            min_contract_step, price
        )
        if per_contract_margin <= 0:
            return 0

        step = Decimal(str(min_contract_step))
        lots = (
            Decimal(str(available_balance)) / Decimal(str(per_contract_margin))
        ).to_integral_value(rounding=ROUND_DOWN)
        contracts = lots * step

        while (
            contracts > 0
            and self.required_margin_for_contracts(float(contracts), price)
            > available_balance
        ):
            contracts -= step

        return self.to_lot_grid(contracts)

    def base_order(self) -> BotModel:
        """
        Executes entry order for bot which:
        - fills out the deal
        - sets out logic for conditional limit
        - handles immediate entry orders
        - validates margin requirements for the entry order
        - submits the entry order to the exchange
        - returns the bot model after submission
        """
        if self.active_bot.entry_mode == EntryMode.conditional_limit:
            # Handle conditional limit entry separately
            return ConditionalEntry(self).submit()

        with submission_guard(self.active_bot.id, self.crud_class) as (bot, session):
            self.active_bot = bot
            if (
                bot.entry_mode != EntryMode.immediate
                or bot.status in {Status.completed, Status.error}
                or any(order.deal_type == DealType.base_order for order in bot.orders)
            ):
                return bot
            if bot.deal.entry_client_oid is not None:
                restored = self.restore_entry_order(bot.deal.entry_client_oid)
                if restored is None:
                    return bot
                order, contracts, entry_limit_price = restored
            else:
                settings = self.settings_crud(session)
                if (
                    self.crud_class is BotTableCrud
                    and bot.status not in ACTIVE_BOT_STATUSES
                ):
                    require_live_bot_slot(
                        session, settings.get_settings().max_active_autotrade_bots
                    )
                mismatch = settings.venue_mismatch(bot.exchange_id)
                if mismatch:
                    raise BinbotErrors(mismatch)
                if bot.fiat_order_size <= 0:
                    raise BinbotErrors("Fiat order size must be set.")
                available_balance = self.compute_available_balance()
                pricing = EntryPricing(
                    bot,
                    self.futures_api,
                    self.exchange_symbol,
                    self.contract_spec,
                    self.tick_size,
                    self.controller,
                )
                candidate_limit_price = pricing.body_capped_entry_limit_price()
                sized_contracts = self.size_entry_contracts(
                    available_balance, candidate_limit_price
                )
                if sized_contracts <= 0:
                    min_contract_margin = self.required_margin_for_contracts(
                        self.contract_spec.lot_size, candidate_limit_price
                    )
                    raise BinbotErrors(
                        f"Required futures margin {min_contract_margin} {self.fiat} for the minimum contract size "
                        f"exceeds available balance {available_balance} {self.fiat}."
                    )
                entry_limit_price = pricing.prepare_entry_limit_price(
                    candidate_limit_price
                )
                self.validate_entry_margin(
                    sized_contracts, entry_limit_price, available_balance
                )
                contracts = sized_contracts
                order = self.submit_entry_order(
                    sized_contracts,
                    entry_limit_price,
                    post_only=False,
                )

            pending_entry_minutes = 5
            if bot.name == TOP_GAINER_EARLY_MOMENTUM_ALGO:
                pending_entry_minutes = (
                    self.interval_ms
                    * TOP_GAINER_EARLY_MOMENTUM_PENDING_ENTRY_CANDLES
                    // 60_000
                )
            elif bot.name == TOP_GAINER_FAILURE_REVERSAL_ALGO:
                pending_entry_minutes = (
                    TOP_GAINER_FAILURE_REVERSAL_PENDING_ENTRY_TTL_MS // 60_000
                )
            return self.record_entry_order(
                order,
                contracts,
                entry_limit_price,
                pending_entry_minutes=pending_entry_minutes,
            )

    def restore_entry_order(
        self, client_oid: str
    ) -> tuple[OrderBase, float, float] | None:
        """Adopt the original exchange identity after an ambiguous acknowledgement."""
        details = self.futures_api.get_order(
            self.exchange_symbol, client_oid=client_oid
        )
        if details is None:
            self.active_bot.add_log(
                "Entry acknowledgement unresolved; retaining clientOid without resubmitting."
            )
            self.active_bot.status = Status.pending
            self.controller.save(self.active_bot)
            return None
        contracts = details.size
        entry_limit_price = details.price
        order = OrderBase(
            order_id=details.order_id,
            client_oid=client_oid,
            requested_qty=contracts,
            pair=self.exchange_symbol,
            order_type="limit",
            time_in_force="GTC",
            order_side="sell" if self.active_bot.position == Position.short else "buy",
            price=details.avg_price,
            qty=details.filled_size,
            timestamp=details.created_at,
            status=finished_status(details),
            deal_type=DealType.base_order,
        )
        return order, contracts, entry_limit_price

    def max_contracts_for_stop_risk(self, price: float) -> float | None:
        """Whole lots whose loss from ``price`` to the planned stop fits its budget.

        ``stop_loss`` is the budgeted stop. At the planned entry a margin-sized
        position loses ``fiat_order_size * futures_leverage * stop_loss / 100``
        at the planned stop: leverage only turns margin into notional here, the
        loss itself is the price move. A worse limit keeps the planned stop
        price, so each contract loses more and the same budget buys fewer.
        At or better than the planned entry the margin-sized contracts already
        fit, so there is nothing to cap (None), as for bots without a plan.
        """
        bot = self.active_bot
        planned_stop = planned_invalidation_price(bot)
        if planned_stop is None or bot.entry_price is None:
            return None
        direction = position_direction(bot.position)
        limit = to_decimal(price)
        if (limit - to_decimal(bot.entry_price)) * direction <= 0:
            return None
        stop_price = to_decimal(planned_stop)
        budget = (
            to_decimal(bot.fiat_order_size)
            * bot.futures_leverage
            * to_decimal(bot.stop_loss)
            / 100
        )
        multiplier = to_decimal(self.contract_spec.multiplier)
        loss_per_contract = (limit - stop_price) * direction * multiplier
        return self.to_lot_grid(budget / loss_per_contract)

    def size_entry_contracts(self, available_balance: float, price: float) -> float:
        """Clamp margin sizing to affordable contracts and the stop-loss budget."""
        margin_sized_contracts = self.calculate_contracts(
            self.active_bot.fiat_order_size, price
        )
        if margin_sized_contracts <= 0:
            raise BinbotErrors(
                "Calculated contracts is 0. Check if the order size, stop loss, and risk settings are correct."
            )
        contracts = min(
            margin_sized_contracts,
            self.max_contracts_for_margin(available_balance, price),
        )
        if 0 < contracts < margin_sized_contracts:
            self.active_bot.add_log(
                f"Futures order downsized from {margin_sized_contracts} to "
                f"{contracts} contracts because required margin exceeded available balance."
            )
        stop_risk_contracts = self.max_contracts_for_stop_risk(price)
        if stop_risk_contracts is not None and stop_risk_contracts < contracts:
            if stop_risk_contracts <= 0:
                raise BinbotErrors(
                    f"One lot at limit {price} loses more at the planned stop than "
                    "the stop-loss budget allows."
                )
            self.active_bot.add_log(
                f"Futures order downsized from {contracts} to {stop_risk_contracts} "
                f"contracts: limit {price} is worse than the planned entry "
                f"{self.active_bot.entry_price}, and the loss at the planned stop "
                "must stay within the stop-loss budget."
            )
            contracts = stop_risk_contracts
        notional = self.notional_for_contracts(contracts, price)
        if notional < self.contract_spec.min_notional:
            raise BinbotErrors(
                f"Order value {round_numbers(notional, 8)} {self.fiat} for {contracts} "
                f"contracts is below the exchange minimum of "
                f"{self.contract_spec.min_notional} {self.fiat}."
            )
        return contracts

    def validate_entry_margin(
        self, contracts: float, price: float, available_balance: float
    ) -> None:
        """Recheck the final exchange price and record the margin committed."""
        required_margin = self.required_margin_for_contracts(contracts, price)
        if required_margin > available_balance:
            raise BinbotErrors(
                f"Required futures margin {required_margin} {self.fiat} for {contracts} contracts "
                f"exceeds available balance {available_balance} {self.fiat}."
            )
        notional = round_numbers(self.notional_for_contracts(contracts, price), 8)
        recovery_params = self.active_bot.recovery_params
        if (
            self._is_recovery_bot()
            and recovery_params is not None
            and recovery_params.source_contracts > 0
            and contracts < recovery_params.source_contracts * 0.60
        ):
            self.active_bot.add_log(
                "underpowered_recovery: "
                f"opening {contracts} contracts, below 60% of source "
                f"{recovery_params.source_contracts} contracts."
            )
        self.active_bot.add_log(
            f"Futures activation sizing: contracts={contracts}, notional={notional} {self.fiat}, "
            f"leverage={self.active_bot.futures_leverage}x, required_margin={required_margin} {self.fiat}, "
            f"available_balance={available_balance} {self.fiat}, planned_margin={self.active_bot.fiat_order_size} {self.fiat}."
        )

    def submit_entry_order(
        self, contracts: float, price: float, *, post_only: bool
    ) -> OrderBase:
        """Persist a client identity before sending any order to the exchange.

        The identity is kept when the outcome is unknown, so the order is
        looked up and never sent twice. A refusal placed nothing, so the
        identity is cleared: a conditional entry retries until it expires,
        and an immediate entry returns to its earlier status.
        """
        client_oid = str(uuid4())
        previous_status = self.active_bot.status
        self.active_bot.status = Status.pending
        self.active_bot.deal.entry_client_oid = client_oid
        self.controller.save(self.active_bot)
        try:
            return self.futures_api.place_futures_limit_order(
                symbol=self.exchange_symbol,
                side=OrderSide.sell
                if self.active_bot.position == Position.short
                else OrderSide.buy,
                size=contracts,
                leverage=self.active_bot.futures_leverage,
                price=price,
                time_in_force=TimeInForce.gtc,
                post_only=post_only,
                reduce_only=False,
                client_oid=client_oid,
            )
        except OrderRejected:
            self.active_bot.deal.entry_client_oid = None
            if self.active_bot.entry_mode == EntryMode.immediate:
                self.active_bot.status = previous_status
            self.controller.save(self.active_bot)
            raise

    def record_entry_order(
        self,
        order: OrderBase,
        contracts: float,
        entry_limit_price: float,
        *,
        pending_entry_minutes: float,
    ) -> BotModel:
        """Keep acknowledgements pending until streaming verifies actual fills."""
        order.deal_type = DealType.base_order
        stored_order = OrderModel(**order.model_dump())
        self.active_bot.orders.append(stored_order)
        stored_order.status = OrderStatus.NEW
        stored_order.qty = contracts
        self.active_bot.deal.base_order_size = contracts
        self.active_bot.deal.opening_timestamp = stored_order.timestamp
        self.active_bot.status = Status.pending
        self.controller.update_logs(
            bot=self.active_bot,
            log_message=(
                f"Futures entry limit order {stored_order.order_id} submitted at {entry_limit_price} "
                f"with {contracts} contracts. Bot is pending for up to "
                f"{pending_entry_minutes} minutes awaiting fill confirmation by lifecycle order updates."
            ),
        )
        self.controller.save(self.active_bot)
        return self.active_bot

    def recompute_derived_prices(self) -> BotModel:
        """
        Pure in-memory recomputation of derived deal prices from the bot's
        percent parameters and opening price. Safe to call every tick — does
        no exchange I/O, places no orders.
        """
        direction = self._direction_multiplier()

        # edge case, should be set from base_order
        if self.active_bot.deal.opening_price == 0:
            for order in self.active_bot.orders:
                if order.deal_type == DealType.base_order:
                    self.active_bot.deal.opening_price = order.price
                    self.active_bot.deal.opening_qty = order.qty
                    if self.active_bot.deal.current_position_qty == 0:
                        self.active_bot.deal.current_position_qty = order.qty
                    self.active_bot.deal.opening_timestamp = order.timestamp
                    break

        # An armed trail has locked its stop, which stop_loss no longer sets.
        if self.active_bot.stop_loss > 0 and not trailing_armed(self.active_bot):
            self.active_bot.deal.stop_loss_price = protective_stop_price(
                stop_loss_base_price(self.active_bot),
                self.active_bot.stop_loss,
                direction,
                self.tick_size,
            )

        # A fixed target applies only when trailing is off; 0 otherwise, or
        # when take_profit is off, so it is neither shown nor triggered.
        self.active_bot.deal.take_profit_price = (
            0.0
            if self.active_bot.trailing
            else take_profit_price(
                self.active_bot.deal.opening_price,
                self.active_bot.take_profit,
                direction,
                self.tick_size,
            )
        )

        if (
            self.active_bot.trailing
            and self.active_bot.trailing_deviation > 0
            and self.active_bot.trailing_profit > 0
        ):
            # The next trigger is measured from the armed trail, or from the
            # entry while the trail is not armed.
            reference_price = (
                self.active_bot.deal.stop_loss_price
                if trailing_armed(self.active_bot)
                else self.active_bot.deal.opening_price
            )
            trailing_profit_price = reference_price * (
                1 + direction * (self.active_bot.trailing_profit / 100)
            )
            self.active_bot.deal.trailing_profit_price = floor_price_to_tick(
                trailing_profit_price, self.tick_size
            )
        return self.active_bot

    def open_deal(self) -> BotModel:
        base_order = next(
            (
                bo_deal
                for bo_deal in self.active_bot.orders
                if bo_deal.deal_type == DealType.base_order
            ),
            None,
        )

        if (
            base_order is not None
            and self.active_bot.entry_mode == EntryMode.conditional_limit
            and self.active_bot.status == Status.inactive
            and self.active_bot.deal.opening_price == 0
        ):
            raise BinbotErrors(
                "This conditional entry has expired. Create a new bot to submit another order."
            )

        # A finished entry with no fill has no order left to wait for. Saving it
        # as pending would take a live slot that nothing releases.
        if (
            base_order is not None
            and base_order.status
            in {OrderStatus.CANCELED, OrderStatus.EXPIRED, OrderStatus.REJECTED}
            and self.active_bot.deal.opening_price == 0
        ):
            raise BinbotErrors(
                "This entry ended without a fill. Create a new bot to submit another order."
            )

        if not base_order:
            if (
                self.active_bot.entry_mode == EntryMode.conditional_limit
                and self.active_bot.deal.entry_client_oid is None
                and self.active_bot.status != Status.pending
            ):
                # Activation arms a new candidate; a pending one is already armed.
                ConditionalEntry(self).arm()
            self.active_bot.add_log(
                f"Opening new future deal for {self.exchange_symbol}..."
            )
            self.base_order()
            if self.active_bot.status in {Status.error, Status.completed} or (
                not self.active_bot.orders
                and self.active_bot.deal.entry_client_oid is None
            ):
                return self.active_bot

        # Entry not filled yet (opening_price == 0): leave the bot pending and
        # return. order_updates() will promote it to active once KuCoin confirms
        # the fill by calling open_deal() again, which will reach the branch below.
        if self.active_bot.deal.opening_price == 0:
            self.active_bot.status = Status.pending
            self.active_bot.add_log(
                "Entry order is live but not yet filled; bot set to pending."
            )
            self.controller.save(self.active_bot)
            return self.active_bot

        # Entry is filled (opening_price > 0): activate / reactivate. This is the
        # one path for every parameter change: terminal or agent saves and
        # streaming strategy updates. An armed trail stays armed: recompute
        # derived prices, then bring the exchange stop and take profit in line.
        try:
            # Tighten first: the next trailing trigger is derived from the stop.
            self.tighten_armed_trail()
            self.recompute_derived_prices()
            self.reconcile_exchange_sl()
            self.reconcile_take_profit()
        finally:
            # The entry has filled even if native protection could not be
            # placed. Its filled position stays active for order reconciliation
            # rather than being stranded in pending.
            if self.active_bot.status != Status.completed:
                self.active_bot.status = Status.active
            self.controller.save(self.active_bot)
        return self.active_bot
