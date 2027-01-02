"""Conditional entry workflow for futures."""

from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING, NoReturn

from kucoin_universal_sdk.model.common import RestError
from pybinbot import (
    BinbotErrors,
    BotModel,
    DealType,
    EntryMode,
    HyperliquidErrors,
    Position,
    Status,
    ceil_price_to_tick,
    floor_price_to_tick,
    timestamp,
)
from sqlalchemy import or_
from sqlmodel import Session, col, func, select

from api.databases.crud.bot_crud import (
    ACTIVE_BOT_STATUSES,
    BotTableCrud,
    require_live_bot_slot,
)
from api.tools.utils import submission_guard

if TYPE_CHECKING:
    from api.deals.futures.futures_deal import FuturesPositionDeal


class EntryCapacityError(BinbotErrors):
    """The candidate may retry when an execution slot becomes available."""


class ConditionalEntryStopped(BinbotErrors):
    """The candidate's status and stop reason were saved before submission."""


class ConditionalEntryClosed(ConditionalEntryStopped):
    """An unfunded candidate was archived before exchange submission."""


class ConditionalEntryExpired(ConditionalEntryStopped):
    """An expired candidate was set inactive before exchange submission."""


class ConditionalEntry:
    """Arm, trigger or adopt an explicit-price entry without immediate repricing."""

    def __init__(self, execution: FuturesPositionDeal) -> None:
        self.execution = execution

    def close(self, bot: BotModel, reason: str) -> NoReturn:
        """Preserve a failed candidate and its closure reason for analysis."""
        bot.status = Status.closed
        message = f"Conditional entry closed: {reason}"
        bot.add_log(message)
        self.execution.controller.save(bot)
        raise ConditionalEntryClosed(message)

    def expire(self, bot: BotModel, reason: str) -> NoReturn:
        bot.status = Status.inactive
        message = f"Conditional entry {reason}; bot set to inactive."
        bot.add_log(message)
        self.execution.controller.save(bot)
        raise ConditionalEntryExpired(message)

    @contextmanager
    def entry_submission(
        self, *, check_capacity: bool = True
    ) -> Generator[tuple[BotModel, Session]]:
        with submission_guard(
            self.execution.active_bot.id, self.execution.crud_class
        ) as (bot, session):
            self.execution.active_bot = bot
            try:
                if (
                    check_capacity
                    and bot.entry_mode == EntryMode.conditional_limit
                    and bot.status == Status.pending
                    and bot.deal.entry_client_oid is None
                    and not bot.orders
                    and timestamp() < bot.entry_expires_at
                ):
                    settings = self.execution.settings_crud(session).get_settings()
                    bots = self.execution.crud_class.bot_table
                    deals = self.execution.crud_class.deal_table
                    occupied = session.exec(
                        select(func.count())
                        .select_from(bots)
                        .join(deals)
                        .where(bots.id != bot.id)
                        .where(col(bots.status).in_((Status.active, Status.pending)))
                        .where(
                            or_(
                                col(bots.status) == Status.active,
                                col(bots.entry_mode) == EntryMode.immediate,
                                col(deals.entry_client_oid).is_not(None),
                                col(deals.opening_qty) > 0,
                            )
                        )
                    ).one()
                    if occupied >= settings.max_active_autotrade_bots:
                        raise EntryCapacityError("Waiting for an available bot slot")
                yield bot, session
            except ConditionalEntryStopped:
                # The status and reason are already saved.
                raise
            except (BinbotErrors, ValueError, RestError, HyperliquidErrors) as error:
                message = f"Conditional entry deferred: {error}"
                previous = next(
                    (
                        log.partition("] ")[2]
                        for log in reversed(bot.logs)
                        if log.partition("] ")[2].startswith(
                            "Conditional entry deferred:"
                        )
                    ),
                    None,
                )
                if previous != message:
                    bot.add_log(message)
                    try:
                        # Append only the log: saving the whole bot could overwrite
                        # exchange reconciliation or recreate a concurrently deleted bot.
                        # update_logs supplies its own timestamp, so pass raw text.
                        self.execution.controller.update_logs(
                            log_message=message, bot=bot
                        )
                    except Exception:
                        logging.exception(
                            "Could not persist conditional entry log for %s", bot.id
                        )
                raise

    def arm(self) -> BotModel:
        """Mark a manually activated candidate pending before its first submission.

        A new live candidate must have a slot before it becomes pending.
        Streaming can retry submission for a pending candidate. It never arms
        one, so a stale worker cannot revive a deactivated bot.
        """
        with self.entry_submission(check_capacity=False) as (bot, session):
            self.execution.active_bot = bot
            if (
                bot.entry_mode != EntryMode.conditional_limit
                or bot.status == Status.closed
            ):
                return bot
            if bot.deal.entry_client_oid is None and not bot.orders:
                # A pending bot blocks an exchange change and cannot be
                # deactivated on another exchange, so check before arming.
                settings = self.execution.settings_crud(session)
                if (
                    self.execution.crud_class is BotTableCrud
                    and bot.status not in ACTIVE_BOT_STATUSES
                ):
                    require_live_bot_slot(
                        session, settings.get_settings().max_active_autotrade_bots
                    )
                mismatch = settings.venue_mismatch(bot.exchange_id)
                if mismatch:
                    raise BinbotErrors(mismatch)
                if timestamp() >= bot.entry_expires_at:
                    self.expire(bot, "expired before activation")
                bot.status = Status.pending
                bot.add_log("Conditional entry armed; submitting its limit order")
                self.execution.controller.save(bot)
            return bot

    def submit(self) -> BotModel:
        """Place the limit order at the explicit entry price right away.

        The order rests on the exchange until it fills, is cancelled or expires.
        Streaming reconciles the fill through order_updates, which then calls
        open_deal to activate the bot. A retry reuses the persisted identity
        and expiry instead of sending a second order.
        """
        execution = self.execution
        with self.entry_submission() as (bot, session):
            execution.active_bot = bot
            if (
                bot.entry_mode != EntryMode.conditional_limit
                or bot.status != Status.pending
                or any(order.deal_type == DealType.base_order for order in bot.orders)
            ):
                return bot

            client_oid = bot.deal.entry_client_oid
            if client_oid is None:
                # Read under the submission lock, so it cannot change now.
                mismatch = self.execution.settings_crud(session).venue_mismatch(
                    bot.exchange_id
                )
                if mismatch:
                    raise BinbotErrors(mismatch)
            if client_oid is not None:
                restored = execution.restore_entry_order(client_oid)
                if restored is None:
                    return bot
                order, contracts, limit_price = restored
            else:
                if timestamp() >= bot.entry_expires_at:
                    self.expire(bot, "expired before submission")
                if bot.entry_price is None:
                    raise BinbotErrors("Conditional entry requires an entry price")
                tick_size = execution.tick_at(bot.entry_price)
                limit_price = (
                    ceil_price_to_tick(bot.entry_price, tick_size)
                    if bot.position == Position.short
                    else floor_price_to_tick(bot.entry_price, tick_size)
                )
                if bot.fiat_order_size <= 0:
                    raise BinbotErrors("Fiat order size must be set.")
                available_balance = execution.futures_api.get_balance(
                    execution.fiat
                ).available
                sized_contracts = execution.size_entry_contracts(
                    available_balance, limit_price
                )
                if sized_contracts <= 0:
                    self.close(bot, "insufficient futures funds")
                execution.validate_entry_margin(
                    sized_contracts, limit_price, available_balance
                )
                if timestamp() >= bot.entry_expires_at:
                    self.expire(bot, "expired before submission")
                contracts = sized_contracts
                order = execution.submit_entry_order(
                    sized_contracts, limit_price, post_only=False
                )

            return execution.record_entry_order(
                order,
                contracts,
                limit_price,
                pending_entry_minutes=max(
                    0, (bot.entry_expires_at - timestamp()) / 60_000
                ),
            )
