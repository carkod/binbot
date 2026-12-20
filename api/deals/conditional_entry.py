"""Conditional KuCoin entry workflow."""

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
    Position,
    Status,
    ceil_price_to_tick,
    floor_price_to_tick,
    timestamp,
)
from sqlalchemy import or_
from sqlmodel import col, func, select

from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.tables.bot_table import BotTable
from api.databases.tables.deal_table import DealTable
from api.tools.utils import submission_guard
from api.exchange_apis.kucoin.futures.balance import KucoinFuturesBalance

if TYPE_CHECKING:
    from api.exchange_apis.kucoin.futures.futures_deal import KucoinPositionDeal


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

    def __init__(self, execution: KucoinPositionDeal) -> None:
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
    def entry_submission(self, *, check_capacity: bool = True) -> Generator[BotModel]:
        with submission_guard(self.execution.active_bot.id) as (bot, session):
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
                    settings = AutotradeCrud(session).get_settings()
                    occupied = session.exec(
                        select(func.count())
                        .select_from(BotTable)
                        .join(DealTable)
                        .where(BotTable.id != bot.id)
                        .where(
                            col(BotTable.status).in_((Status.active, Status.pending))
                        )
                        .where(
                            or_(
                                col(BotTable.status) == Status.active,
                                col(BotTable.entry_mode) == EntryMode.immediate,
                                col(DealTable.entry_client_oid).is_not(None),
                                col(DealTable.opening_qty) > 0,
                            )
                        )
                    ).one()
                    if occupied >= settings.max_active_autotrade_bots:
                        raise EntryCapacityError("Waiting for an available bot slot")
                yield bot
            except ConditionalEntryStopped:
                # The status and reason are already saved.
                raise
            except (BinbotErrors, ValueError, RestError) as error:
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

        Persisting `pending` first lets streaming retry the submission when no
        execution slot is free yet. Streaming itself never calls this: a stale
        worker must not revive a candidate that was deactivated meanwhile.
        """
        with self.entry_submission(check_capacity=False) as bot:
            self.execution.active_bot = bot
            if (
                bot.entry_mode != EntryMode.conditional_limit
                or bot.status == Status.closed
            ):
                return bot
            if bot.deal.entry_client_oid is None and not bot.orders:
                if timestamp() >= bot.entry_expires_at:
                    self.expire(bot, "expired before activation")
                bot.status = Status.pending
                bot.add_log("Conditional entry armed; submitting its limit order")
                self.execution.controller.save(bot)
            return bot

    def submit(self) -> BotModel:
        """Place the limit order at the explicit entry price right away.

        The order rests on KuCoin until it fills, is cancelled or expires.
        Streaming reconciles the fill through order_updates, which then calls
        open_deal to activate the bot. A retry reuses the persisted identity
        and expiry instead of sending a second order.
        """
        execution = self.execution
        with self.entry_submission() as bot:
            execution.active_bot = bot
            if (
                bot.entry_mode != EntryMode.conditional_limit
                or bot.status != Status.pending
                or any(order.deal_type == DealType.base_order for order in bot.orders)
            ):
                return bot

            client_oid = bot.deal.entry_client_oid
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
                tick_size = float(execution.kucoin_symbol_data.tick_size)
                limit_price = (
                    ceil_price_to_tick(bot.entry_price, tick_size)
                    if bot.position == Position.short
                    else floor_price_to_tick(bot.entry_price, tick_size)
                )
                if bot.fiat_order_size <= 0:
                    raise BinbotErrors("Fiat order size must be set.")
                _, _, available_balance = (
                    KucoinFuturesBalance().compute_futures_balance()
                )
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
