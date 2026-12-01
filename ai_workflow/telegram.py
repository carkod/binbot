"""Telegram parameter proposals, with approval tied to a persisted message."""

from asyncio import to_thread
from html import escape
import logging
import re
from time import time

from telegram import (
    Bot,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from ai_workflow.config import WorkflowConfig
from ai_workflow.production import ProductionApi
from ai_workflow.proposals import ExitProposal, ProposalStore


CALLBACK_PATTERN = r"^exit:([a-f0-9]{32}):(approve|deny)$"
logger = logging.getLogger(__name__)


async def log_telegram_error(
    update: object, context: ContextTypes.DEFAULT_TYPE
) -> None:
    # Exception messages from HTTP clients can contain the bot token in a URL.
    logger.error("Telegram approval handler failed (%s)", type(context.error).__name__)


async def send_proposal(
    bot: Bot,
    config: WorkflowConfig,
    store: ProposalStore,
    proposal: ExitProposal,
) -> None:
    if proposal.expires_at <= time():
        raise ValueError("The proposal has expired")
    link = f"{config.terminal_url}/bots/futures/new/{proposal.symbol}"
    lines = [
        f"{key}: {str(getattr(proposal.before, key)).removesuffix('.0')} → "
        f"{str(value).removesuffix('.0')}"
        for key, value in proposal.changes.items()
    ]
    lines.extend(
        ("", f'<a href="{escape(link, quote=True)}">{escape(proposal.symbol)}</a>')
    )
    buttons = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Approve", callback_data=f"exit:{proposal.id}:approve"
                ),
                InlineKeyboardButton("Deny", callback_data=f"exit:{proposal.id}:deny"),
            ]
        ]
    )
    store.create(proposal, config.chat_id)
    try:
        message = await bot.send_message(
            chat_id=config.chat_id,
            text="\n".join(lines),
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            reply_markup=buttons,
        )
    except TelegramError as error:
        store.finish(proposal.id, applied=False, error=type(error).__name__)
        raise RuntimeError(
            f"Telegram delivery failed ({type(error).__name__})"
        ) from None
    store.attach_message(proposal, message.message_id)


class ApprovalHandler:
    def __init__(
        self, config: WorkflowConfig, store: ProposalStore, api: ProductionApi
    ) -> None:
        self.config = config
        self.store = store
        self.api = api

    async def handle(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return
        if query.from_user.id != self.config.approver_id:
            await query.answer(
                "Only the configured approver can decide.", show_alert=True
            )
            return
        message = query.message
        if message is None or message.chat.id != self.config.chat_id:
            await query.answer(
                "This proposal does not belong to this chat.", show_alert=True
            )
            return
        match = re.fullmatch(CALLBACK_PATTERN, query.data or "")
        if match is None:
            await query.answer("Unknown proposal.")
            return
        proposal_id, action = match.groups()
        proposal = self.store.decide(
            proposal_id,
            approve=action == "approve",
            chat_id=message.chat.id,
            message_id=message.message_id,
            user_id=query.from_user.id,
            now=time(),
        )
        if proposal is None:
            await query.answer(
                "This proposal has expired or was already handled.", show_alert=True
            )
            return
        await query.answer("Updating bot…" if action == "approve" else "Denied.")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            logger.warning("Could not remove proposal buttons: %s", proposal.id)
        if action == "deny":
            return
        try:
            await to_thread(self.api.apply, proposal)
        except Exception as error:
            # A timed-out write may have succeeded. Never retry approval writes.
            self.store.finish(proposal.id, applied=False, error=type(error).__name__)
            logger.error(
                "Proposal %s needs inspection (%s)", proposal.id, type(error).__name__
            )
            result = "Update could not be confirmed. Check the bot before trying again."
        else:
            self.store.finish(proposal.id, applied=True)
            result = "Parameters updated."
        await context.bot.send_message(
            chat_id=self.config.chat_id,
            text=result,
            reply_to_message_id=message.message_id,
        )
