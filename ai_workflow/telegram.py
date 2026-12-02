"""Telegram parameter proposals, with approval tied to a persisted message."""

from asyncio import sleep, to_thread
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
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from ai_workflow.config import WorkflowConfig
from ai_workflow.production import ProductionApi
from ai_workflow.proposals import APPROVAL_TIMEOUT_SECONDS, ExitProposal, ProposalStore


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
) -> ExitProposal:
    if proposal.expires_at <= time():
        raise ValueError("The proposal has expired")
    if store.awaiting_response(proposal.bot_id, time()):
        raise ValueError("This bot already has an update awaiting a response")
    link = f"{config.terminal_url}/bots/futures/new/{proposal.symbol}"
    lines = [
        f'<b>🔔 <a href="{escape(link, quote=True)}">{escape(proposal.symbol)}</a></b>',
        "",
    ]
    lines.extend(
        f"<b>{key}</b>: {str(getattr(proposal.before, key)).removesuffix('.0')} → "
        f"<b>{str(value).removesuffix('.0')}</b>"
        for key, value in proposal.changes.items()
    )
    buttons = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ Approve",
                    callback_data=f"exit:{proposal.id}:approve",
                    style="success",
                ),
                InlineKeyboardButton(
                    "❌ Deny", callback_data=f"exit:{proposal.id}:deny", style="danger"
                ),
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
    delivered = proposal.model_copy(
        update={"expires_at": time() + APPROVAL_TIMEOUT_SECONDS}
    )
    store.attach_message(delivered, message.message_id)
    return delivered


async def expire_due_proposals(bot: Bot, store: ProposalStore, now: float) -> None:
    # Expire atomically before touching Telegram so late clicks cannot race cleanup.
    for message in store.expired_messages(now):
        try:
            await bot.edit_message_reply_markup(
                chat_id=message.chat_id,
                message_id=message.message_id,
                reply_markup=None,
            )
        except BadRequest as error:
            if (
                "message is not modified" in str(error).lower()
                or "message to edit not found" in str(error).lower()
            ):
                store.mark_buttons_removed(message.proposal_id)
            else:
                logger.warning(
                    "Expired proposal button cleanup rejected: %s", message.proposal_id
                )
        except TelegramError as error:
            logger.warning(
                "Expired proposal button cleanup failed: %s (%s)",
                message.proposal_id,
                type(error).__name__,
            )
        else:
            store.mark_buttons_removed(message.proposal_id)


async def maintain_proposals(bot: Bot, store: ProposalStore) -> None:
    while True:
        try:
            await expire_due_proposals(bot, store, time())
        except Exception as error:
            logger.error(
                "Proposal expiry maintenance failed (%s)", type(error).__name__
            )
        await sleep(1)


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
