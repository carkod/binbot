"""First workflow stage: send and process Telegram parameter approvals."""

import argparse
import asyncio
from contextlib import contextmanager
from fcntl import LOCK_EX, LOCK_NB, flock
import logging
from time import time
from typing import Iterator
from uuid import UUID

from telegram import Bot
from telegram.error import TelegramError
from telegram.ext import ApplicationBuilder, CallbackQueryHandler

from ai_workflow.config import WORKFLOW_DIR, WorkflowConfig, load_config
from ai_workflow.production import ProductionApi, validate_manual_bot
from ai_workflow.proposals import (
    ExitParameters,
    ExitProposal,
    ProposalStore,
    exit_parameters,
)
from ai_workflow.telegram import (
    CALLBACK_PATTERN,
    ApprovalHandler,
    log_telegram_error,
    send_proposal,
)


@contextmanager
def listener_lock() -> Iterator[None]:
    with (WORKFLOW_DIR / "listener.lock").open("w") as lock:
        try:
            flock(lock, LOCK_EX | LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("The approval listener is already running") from None
        yield


async def check_telegram(config: WorkflowConfig) -> None:
    async with Bot(config.telegram_token) as bot:
        info = await bot.get_webhook_info()
        if info.url:
            raise RuntimeError(
                "This Telegram bot already has a webhook; use a separate bot"
            )


async def propose(config: WorkflowConfig, args: argparse.Namespace) -> None:
    api = ProductionApi(config)
    bot = await asyncio.to_thread(api.get_bot, args.bot_id)
    validate_manual_bot(bot)
    before = exit_parameters(bot)
    values = before.model_dump()
    values.update(
        {key: getattr(args, key) for key in values if getattr(args, key) is not None}
    )
    now = time()
    proposal = ExitProposal(
        bot_id=bot.id,
        symbol=bot.pair,
        before=before,
        after=ExitParameters.model_validate(values),
        created_at=now,
        expires_at=now + args.expires_minutes * 60,
    )
    async with Bot(config.telegram_token) as telegram_bot:
        await send_proposal(telegram_bot, config, ProposalStore(), proposal)
    print(f"Proposal sent: {proposal.id}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "listen", help="Receive approvals and apply them through production API"
    )
    proposal_command = commands.add_parser(
        "propose", help="Send a proposal for one active terminal bot"
    )
    proposal_command.add_argument("--bot-id", type=UUID, required=True)
    for field in ExitParameters.model_fields:
        proposal_command.add_argument(f"--{field.replace('_', '-')}", type=float)
    proposal_command.add_argument(
        "--expires-minutes", type=int, default=15, choices=range(1, 61)
    )
    args = parser.parse_args()
    config = load_config()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    # HTTP client info logs can contain the Telegram token as part of the URL.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    if args.command == "propose":
        asyncio.run(propose(config, args))
        return
    with listener_lock(), asyncio.Runner() as runner:
        runner.run(check_telegram(config))
        handler = ApprovalHandler(config, ProposalStore(), ProductionApi(config))
        application = ApplicationBuilder().token(config.telegram_token).build()
        application.add_handler(
            CallbackQueryHandler(handler.handle, pattern=CALLBACK_PATTERN)
        )
        application.add_error_handler(log_telegram_error)
        application.run_polling(allowed_updates=["callback_query"], close_loop=False)


if __name__ == "__main__":
    try:
        main()
    except TelegramError as error:
        raise SystemExit(f"Telegram request failed ({type(error).__name__})") from None
