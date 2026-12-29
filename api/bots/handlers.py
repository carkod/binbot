"""Bot operations that the live (/bot) and paper trading (/paper-trading)
routes share. The caller passes the tables, settings and deal gateway to use.
"""

import json

from fastapi import HTTPException
from kucoin_universal_sdk.model.common import RestError
from pybinbot import (
    BinanceErrors,
    BinbotErrors,
    BotModel,
    BotResponse,
    BotUpdate,
    DealType,
    EntryMode,
    HyperliquidErrors,
    OrderStatus,
    Status,
)
from pydantic import ValidationError
from sqlmodel import Session

from api.databases.crud.bot_crud import BotEditRejected, BotTableCrud
from api.databases.crud.paper_bot_crud import PaperBotCrud
from api.databases.tables.symbol_table import SymbolTable
from api.deals.conditional_entry import ConditionalEntryStopped
from api.deals.futures.entry_pricing import EntryLiquidityError
from api.deals.gateway import DealGateway


def inactive_symbol_message(session: Session, pair: str) -> str | None:
    """
    Explain why a symbol cannot take a new trade, or None if it can.

    Re-ingestion deactivates delisted, scheduled-for-delisting, pre-market and
    closed contracts. Positions already open on them keep running; only new
    entries are refused.
    """
    symbol = session.get(SymbolTable, pair)
    if symbol is None or symbol.active:
        return None
    reason = f": {symbol.blacklist_reason}" if symbol.blacklist_reason else ""
    return f"{pair} is not an active symbol and cannot open a new trade{reason}"


def edit_configuration(
    bot_id: str, bot_item: BotUpdate, crud: BotTableCrud | PaperBotCrud
) -> BotResponse:
    try:
        updated_row = crud.update_configuration(bot_id, bot_item)
    except ValidationError as error:
        # A rule that spans fields, checked on the bot as it would be saved.
        raise HTTPException(
            status_code=422, detail=json.loads(error.json(include_url=False))
        ) from None
    except BotEditRejected as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    bot_model = BotModel.dump_from_table(updated_row)
    return BotResponse(message="Successfully edited bot.", data=bot_model)


def take_profit_change_deferred(bot: BotModel) -> bool:
    """A take profit still awaiting acknowledgement no longer matches the bot,
    so the change to it could not be applied yet."""
    return any(
        order.deal_type == DealType.take_profit
        and order.status == OrderStatus.NEW
        and str(order.order_id) == f"pending:{order.client_oid}"
        and (
            bot.trailing
            or bot.take_profit <= 0
            or order.stop_price != bot.deal.take_profit_price
        )
        for order in bot.orders
    )


def activate(
    bot_id: str,
    *,
    crud: BotTableCrud | PaperBotCrud,
    gateway_class: type[DealGateway],
    session: Session,
) -> BotResponse:
    """Open the bot's deal, or apply its saved parameters to the open one."""
    bot_row = crud.get_one(bot_id=bot_id)
    bot_model = BotModel.dump_from_table(bot_row)
    # Bots are ephemeral: a completed trade is never reopened.
    if bot_row.status == Status.completed:
        return BotResponse(
            message="Completed bots can't be reactivated; create a new bot.",
            data=bot_model,
            error=1,
        )
    # Before the deal is built: it looks the pair up on the configured exchange.
    mismatch = crud.settings_crud(session).venue_mismatch(bot_row.exchange_id)
    if mismatch:
        crud.update_logs(log_message=mismatch, bot=bot_model)
        return BotResponse(message=mismatch, data=bot_model, error=1)
    deal_gateway = gateway_class(bot_model)
    # Activating an active or pending bot updates the trade it already has;
    # any other status opens a new one, which an inactive symbol refuses.
    if bot_row.status not in (Status.active, Status.pending):
        inactive_reason = inactive_symbol_message(session, bot_row.pair)
        if inactive_reason:
            deal_gateway.update_logs(inactive_reason)
            return BotResponse(message=inactive_reason, data=bot_model, error=1)
    try:
        activated_bot = deal_gateway.open_deal()
        message = "Successfully activated bot."
        if activated_bot.status == Status.pending:
            message = "Entry order submitted; bot pending exchange fill."
        elif bot_row.status == Status.active:
            message = "Successfully updated bot."
        if take_profit_change_deferred(activated_bot):
            return BotResponse(
                message="Stop-loss updates applied; take-profit change is deferred until acknowledgement resolves. Activate again after order_updates.",
                data=activated_bot,
                error=1,
            )
        return BotResponse(message=message, data=activated_bot)
    except ConditionalEntryStopped as e:
        return BotResponse(message=str(e), data=deal_gateway.deal.active_bot, error=1)
    except EntryLiquidityError as e:
        updated_bot = BotModel.dump_from_table(type(crud)().get_one(bot_id=bot_id))
        return BotResponse(message=str(e), data=updated_bot, error=1)
    except (BinbotErrors, BinanceErrors, RestError, HyperliquidErrors) as e:
        if bot_model.entry_mode == EntryMode.conditional_limit:
            current_bot = deal_gateway.deal.active_bot
            if current_bot.logs and current_bot.logs[-1].partition("] ")[2] == (
                f"Conditional entry deferred: {e}"
            ):
                return BotResponse(message=str(e), data=current_bot, error=1)
        deal_gateway.update_logs(str(e))
        return BotResponse(message=str(e), data=bot_model, error=1)


def deactivate(
    bot_id: str,
    *,
    algorithmic_close: bool,
    crud: BotTableCrud | PaperBotCrud,
    gateway_class: type[DealGateway],
) -> BotResponse:
    """Close the bot's deal."""
    bot_model = BotModel.dump_from_table(crud.get_one(bot_id=bot_id))
    mismatch = crud.settings_crud().venue_mismatch(bot_model.exchange_id)
    if mismatch:
        return BotResponse(message=mismatch, data=bot_model, error=1)
    deal_gateway = gateway_class(bot_model)
    try:
        deactivated_bot = deal_gateway.deactivation(algorithmic_close=algorithmic_close)
        return BotResponse(
            message="Successfully triggered panic sell! Bot deactivated.",
            data=deactivated_bot,
        )
    except BinbotErrors as e:
        return BotResponse(message=e.message, data=bot_model, error=1)
